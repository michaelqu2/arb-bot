"""
Wiring tests for bot/ev_live.py — the in-game +EV detector. Mirrors
test_live_detector_nfl.py's style: the shared window state machine
(_recompute_ev_window) is tested directly here since it's NEW code (not
reused from live_detector.py — the combo shape differs, single-leg not
two-leg), but each Live* class's own update_kalshi/update_polymarket is
the main target, including spread's cover_is_long decode in BOTH
orientations and the "only listens to its own venue" behavior that's
genuinely new here (live_detector.py's Live* classes always wire both
venues; these wire exactly one).
"""

import asyncio
from datetime import date

import pytest

from bot import config, ev_matcher
from bot.cfb_ingest import NormalizedTeamTotal
from bot.cfb_ingest import SpreadSide as CfbSpreadSide
from bot.ev_live import (
    LiveEvGame,
    LiveEvSpread,
    LiveEvTeamTotal,
    LiveEvTotal,
    _LIVE_CLASS,
    _recompute_ev_window,
)
from bot.ev_matcher import MatchedVsSharp
from bot.kalshi_orderbook import OrderBook as KalshiBook
from bot.nfl_ingest import GameSide, NormalizedGame, NormalizedSpread, NormalizedTotal, SpreadSide, TotalSide
from bot.polymarket_orderbook import OrderBook as PMBook
from bot.sharp_ingest import (
    NormalizedSharpGame,
    NormalizedSharpSpread,
    NormalizedSharpTeamTotal,
    NormalizedSharpTotal,
    SharpQuote,
)


@pytest.fixture(autouse=True)
def _isolated_db_and_dynamic_param_cache(tmp_path, monkeypatch):
    # recompute() calls bot/ev_matcher.py's sharp_flags(), which reads
    # bot/ev_recalibrate.py's live-tuned thresholds via
    # db.get_dynamic_param() (added 2026-09-21) - isolate the DB so these
    # tests never read the real production DB's actual recalibrated
    # values (see the identical fixture in test_ev_matcher.py).
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(ev_matcher, "_dynamic_param_cache", {})


def _sharp_game():
    sides = {
        "bears": SharpQuote(outcome="bears", fair_prob=0.45, n_books=3),
        "panthers": SharpQuote(outcome="panthers", fair_prob=0.55, n_books=3),
    }
    return NormalizedSharpGame(sport="nfl", game_date=date(2026, 9, 13), away="bears",
                               home="panthers", event_ref="s", sides=sides,
                               match_key="k", game_key="k")


def _matched_game(venue):
    # price_source mirrors real ingest output (bot/nfl_ingest.py's
    # normalize_polymarket_game: away is always the physical "long" side)
    # since LiveEvGame.update_polymarket reads price_source, not a
    # hardcoded away-is-long assumption, to also work correctly for
    # tennis (see bot/ev_live.py's docstring on that method).
    away_source = "pmus_long_quote" if venue == "polymarket_us" else "kalshi_top_of_book"
    home_source = "pmus_short_quote" if venue == "polymarket_us" else "kalshi_top_of_book"
    sides = {
        "bears": GameSide("bears", f"{venue}-bears", None, None, away_source),
        "panthers": GameSide("panthers", f"{venue}-panthers", None, None, home_source),
    }
    record = NormalizedGame(venue=venue, sport="nfl", game_date=date(2026, 9, 13),
                            away="bears", home="panthers", event_ref=venue,
                            sides=sides, match_key="k", game_key="k")
    return MatchedVsSharp(match_key="k", game_date=date(2026, 9, 13), away="bears",
                          home="panthers", venue=venue, sport="nfl", family="game",
                          venue_record=record, sharp_record=_sharp_game(), flags=[])


def test_game_only_exposes_tickers_for_its_own_venue_kalshi():
    g = LiveEvGame(_matched_game("kalshi"))
    assert g.kalshi_away_ticker == "kalshi-bears"
    assert g.kalshi_home_ticker == "kalshi-panthers"
    assert g.pm_slug is None


def test_game_only_exposes_tickers_for_its_own_venue_polymarket():
    g = LiveEvGame(_matched_game("polymarket_us"))
    assert g.pm_slug == "polymarket_us-bears"
    assert g.kalshi_away_ticker is None
    assert g.kalshi_home_ticker is None


def test_game_init_discards_ingest_time_ask_size():
    matched = _matched_game("kalshi")
    matched.venue_record.sides["bears"].ask_size = 99999.5
    g = LiveEvGame(matched)
    assert g.matched.venue_record.sides["bears"].ask_size is None


def test_game_update_kalshi_sets_the_right_side():
    g = LiveEvGame(_matched_game("kalshi"))
    book = KalshiBook(g.kalshi_away_ticker)
    book.apply_snapshot({"market_ticker": g.kalshi_away_ticker,
                         "yes": [[40, 100]], "no": [[58, 30]]}, seq=1)
    g.update_kalshi(g.kalshi_away_ticker, book)
    assert g.matched.venue_record.sides["bears"].ask == 0.42
    assert g.matched.venue_record.sides["bears"].ask_size == 30
    assert g.matched.venue_record.sides["panthers"].ask is None


def test_game_update_polymarket_sets_both_sides():
    g = LiveEvGame(_matched_game("polymarket_us"))
    book = PMBook(g.pm_slug)
    book.apply({"marketSlug": g.pm_slug,
               "bids": [{"px": {"value": "0.4300"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.4500"}, "qty": "20.0"}]})
    g.update_polymarket(book)
    assert g.matched.venue_record.sides["bears"].ask == 0.45
    assert g.matched.venue_record.sides["panthers"].ask == 0.57


def test_game_recompute_derives_flags_fresh_from_ev_matcher():
    matched = _matched_game("kalshi")
    g = LiveEvGame(matched)
    out = []

    class _FakeOut:
        def write(self, s):
            out.append(s)
        def flush(self):
            pass

    matched.sharp_record.sides["bears"].n_books = 1  # below MIN_SHARP_BOOKS_FOR_CONFIDENCE
    g.recompute(_FakeOut(), 0.02, 1000.0)
    assert any("low confidence" in f for f in g.matched.flags)


# --- total ------------------------------------------------------------------


def _matched_total(venue):
    sides = {"over": TotalSide("over", f"{venue}-over", None, None, "t"),
            "under": TotalSide("under", f"{venue}-under", None, None, "t")}
    record = NormalizedTotal(venue=venue, sport="nfl", game_date=date(2026, 9, 13),
                             away="bears", home="panthers", line=44.5, event_ref=venue,
                             sides=sides, match_key="k", game_key="k")
    sharp_sides = {"over": SharpQuote("over", 0.48, 3), "under": SharpQuote("under", 0.52, 3)}
    sharp = NormalizedSharpTotal(sport="nfl", game_date=date(2026, 9, 13), away="bears",
                                 home="panthers", line=44.5, event_ref="s",
                                 sides=sharp_sides, match_key="k", game_key="k")
    return MatchedVsSharp(match_key="k", game_date=date(2026, 9, 13), away="bears",
                          home="panthers", venue=venue, sport="nfl", family="total",
                          venue_record=record, sharp_record=sharp, line=44.5, flags=[])


def test_total_only_exposes_ticker_for_its_own_venue():
    t_k = LiveEvTotal(_matched_total("kalshi"))
    assert t_k.kalshi_ticker == "kalshi"
    assert t_k.pm_slug is None
    t_p = LiveEvTotal(_matched_total("polymarket_us"))
    assert t_p.pm_slug == "polymarket_us"
    assert t_p.kalshi_ticker is None


def test_total_update_kalshi_sets_over_and_under():
    t = LiveEvTotal(_matched_total("kalshi"))
    book = KalshiBook(t.kalshi_ticker)
    book.apply_snapshot({"market_ticker": t.kalshi_ticker,
                         "yes": [[45, 50]], "no": [[52, 20]]}, seq=1)
    t.update_kalshi(t.kalshi_ticker, book)
    assert t.matched.venue_record.sides["over"].ask == 0.48
    assert t.matched.venue_record.sides["under"].ask == 0.55


# --- spread -------------------------------------------------------------


def _matched_spread(venue, cover_is_long=None):
    sides = {"cover": SpreadSide("cover", f"{venue}-cover", None, None, "t"),
            "no_cover": SpreadSide("no_cover", f"{venue}-no_cover", None, None, "t")}
    kwargs = {"cover_is_long": cover_is_long} if venue == "polymarket_us" else {}
    record = NormalizedSpread(venue=venue, sport="nfl", game_date=date(2026, 9, 13),
                              away="bears", home="panthers", team="panthers", line=3.5,
                              event_ref=venue, sides=sides, match_key="k", game_key="k",
                              **kwargs)
    sharp_sides = {"cover": SharpQuote("cover", 0.50, 3), "no_cover": SharpQuote("no_cover", 0.50, 3)}
    sharp = NormalizedSharpSpread(sport="nfl", game_date=date(2026, 9, 13), away="bears",
                                  home="panthers", team="panthers", line=3.5, event_ref="s",
                                  sides=sharp_sides, match_key="k", game_key="k")
    return MatchedVsSharp(match_key="k", game_date=date(2026, 9, 13), away="bears",
                          home="panthers", venue=venue, sport="nfl", family="spread",
                          venue_record=record, sharp_record=sharp, team="panthers",
                          line=3.5, flags=[])


def test_spread_update_kalshi_maps_yes_no_directly():
    s = LiveEvSpread(_matched_spread("kalshi"))
    book = KalshiBook(s.kalshi_ticker)
    book.apply_snapshot({"market_ticker": s.kalshi_ticker,
                         "yes": [[55, 10]], "no": [[42, 15]]}, seq=1)
    s.update_kalshi(s.kalshi_ticker, book)
    assert s.matched.venue_record.sides["cover"].ask == 0.58
    assert s.matched.venue_record.sides["no_cover"].ask == 0.45


def test_spread_update_polymarket_when_cover_is_the_long_side():
    s = LiveEvSpread(_matched_spread("polymarket_us", cover_is_long=True))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.6000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.6200"}, "qty": "5.0"}]})
    s.update_polymarket(book)
    assert s.matched.venue_record.sides["cover"].ask == 0.62      # long
    assert s.matched.venue_record.sides["no_cover"].ask == 0.4    # 1 - long_bid


def test_spread_update_polymarket_when_cover_is_the_short_side():
    s = LiveEvSpread(_matched_spread("polymarket_us", cover_is_long=False))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.6000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.6200"}, "qty": "5.0"}]})
    s.update_polymarket(book)
    assert s.matched.venue_record.sides["no_cover"].ask == 0.62   # long
    assert s.matched.venue_record.sides["cover"].ask == 0.4       # 1 - long_bid


# --- team_total (CFB only), added 2026-09-18 ---------------------------------


def _matched_team_total(venue):
    sides = {"yes": CfbSpreadSide("yes", f"{venue}-yes", None, None, "t"),
            "no": CfbSpreadSide("no", f"{venue}-no", None, None, "t")}
    record = NormalizedTeamTotal(venue=venue, sport="cfb", game_date=date(2026, 9, 13),
                                 away="purdue", home="wake forest", team="purdue",
                                 line=21.5, event_ref=venue, sides=sides,
                                 match_key="k", game_key="k")
    sharp_sides = {"yes": SharpQuote("yes", 0.48, 3), "no": SharpQuote("no", 0.52, 3)}
    sharp = NormalizedSharpTeamTotal(sport="cfb", game_date=date(2026, 9, 13), away="purdue",
                                     home="wake forest", team="purdue", line=21.5,
                                     event_ref="s", sides=sharp_sides, match_key="k",
                                     game_key="k")
    return MatchedVsSharp(match_key="k", game_date=date(2026, 9, 13), away="purdue",
                          home="wake forest", venue=venue, sport="cfb", family="team_total",
                          venue_record=record, sharp_record=sharp, team="purdue",
                          line=21.5, flags=[])


def test_team_total_registered_in_live_class_dispatch():
    assert _LIVE_CLASS["team_total"] is LiveEvTeamTotal


def test_team_total_only_exposes_ticker_for_its_own_venue():
    t_k = LiveEvTeamTotal(_matched_team_total("kalshi"))
    assert t_k.kalshi_ticker == "kalshi"
    assert t_k.pm_slug is None
    t_p = LiveEvTeamTotal(_matched_team_total("polymarket_us"))
    assert t_p.pm_slug == "polymarket_us"
    assert t_p.kalshi_ticker is None


def test_team_total_update_kalshi_maps_yes_no_directly():
    # Kalshi streams resting BIDS on both sides (yes_ask = 100 - best_no_
    # bid, no_ask = 100 - best_yes_bid) - same inversion every other
    # update_kalshi test in this file already exercises.
    t = LiveEvTeamTotal(_matched_team_total("kalshi"))
    book = KalshiBook(t.kalshi_ticker)
    book.apply_snapshot({"market_ticker": t.kalshi_ticker,
                         "yes": [[35, 10]], "no": [[60, 15]]}, seq=1)
    t.update_kalshi(t.kalshi_ticker, book)
    assert t.matched.venue_record.sides["yes"].ask == 0.40   # 100 - 60
    assert t.matched.venue_record.sides["no"].ask == 0.65    # 100 - 35


def test_team_total_update_polymarket_long_is_always_yes():
    # No cover_is_long-style decode for team_total - long is always "yes"
    # (confirmed live, see bot/cfb_ingest.py's NormalizedTeamTotal, which
    # has no such field at all).
    t = LiveEvTeamTotal(_matched_team_total("polymarket_us"))
    book = PMBook(t.pm_slug)
    book.apply({"marketSlug": t.pm_slug,
               "bids": [{"px": {"value": "0.6000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.6200"}, "qty": "5.0"}]})
    t.update_polymarket(book)
    assert t.matched.venue_record.sides["yes"].ask == 0.62    # long
    assert t.matched.venue_record.sides["no"].ask == 0.4      # 1 - long_bid


def test_team_total_recompute_derives_flags_fresh():
    t = LiveEvTeamTotal(_matched_team_total("kalshi"))
    t.matched.sharp_record.sides["yes"].n_books = 1  # below MIN_SHARP_BOOKS_FOR_CONFIDENCE
    out = _FakeOut()
    t.recompute(out, 0.02, 1000.0)
    assert any("low confidence" in f for f in t.matched.flags)


# --- _recompute_ev_window state machine -------------------------------------


class _FakeOut:
    def __init__(self):
        self.lines = []
    def write(self, s):
        self.lines.append(s)
    def flush(self):
        pass


class _FakeLive:
    def __init__(self):
        self.matched = type("M", (), {"sport": "nfl", "family": "game",
                                      "match_key": "k", "venue": "kalshi",
                                      "flags": []})()
        self.window_open_since = None
        self.window_peak = None
        self.window_peak_combo = None
        self.window_direction = None


def _combo(edge, direction="kalshi:bears"):
    return {"net_edge": edge, "direction": direction, "outcome": "bears",
           "ask": 0.4, "fair_prob": 0.5, "n_books": 3}


def test_window_opens_when_edge_clears_threshold():
    live = _FakeLive()
    out = _FakeOut()
    _recompute_ev_window(live, _combo(0.05), out, 0.02, 1000.0)
    assert live.window_open_since == 1000.0
    assert live.window_peak == 0.05


def test_window_closes_when_combo_is_none():
    live = _FakeLive()
    out = _FakeOut()
    _recompute_ev_window(live, _combo(0.05), out, 0.02, 1000.0)
    _recompute_ev_window(live, None, out, 0.02, 1010.0)
    assert live.window_open_since is None


def test_window_closes_and_reopens_when_direction_changes_above_threshold():
    live = _FakeLive()
    out = _FakeOut()
    _recompute_ev_window(live, _combo(0.05, "kalshi:bears"), out, 0.02, 1000.0)
    _recompute_ev_window(live, _combo(0.03, "kalshi:panthers"), out, 0.02, 1010.0)
    # closed once (bears) then reopened (panthers) - still open, but peak reset
    assert live.window_open_since == 1010.0
    assert live.window_peak == 0.03
    assert live.window_direction == "kalshi:panthers"


def test_window_tracks_peak_edge_within_the_same_direction():
    live = _FakeLive()
    out = _FakeOut()
    _recompute_ev_window(live, _combo(0.03), out, 0.02, 1000.0)
    _recompute_ev_window(live, _combo(0.07), out, 0.02, 1010.0)
    assert live.window_peak == 0.07
    assert live.window_open_since == 1000.0  # did not reopen - same direction


# --- executor wiring, added 2026-09-18 (Michael: "i want it for both the
# pregame and live game") -----------------------------------------------


def test_recompute_ev_window_does_not_execute_when_no_risk_manager_given(monkeypatch):
    """risk_manager=None (the default everywhere it isn't explicitly wired)
    must stay a pure no-op - every pre-existing detection-only caller/test
    keeps working unchanged."""
    import bot.ev_live as ev_live_mod
    calls = []
    monkeypatch.setattr(ev_live_mod.ev_executor, "execute_ev_opportunity",
                        lambda *a, **k: calls.append((a, k)))
    live = _FakeLive()
    out = _FakeOut()
    _recompute_ev_window(live, _combo(0.05), out, 0.02, 1000.0)
    assert calls == []


def test_recompute_ev_window_executes_when_risk_manager_given(monkeypatch):
    import bot.ev_live as ev_live_mod
    calls = []
    monkeypatch.setattr(ev_live_mod.ev_executor, "execute_ev_opportunity",
                        lambda *a, **k: calls.append((a, k)))
    live = _FakeLive()
    out = _FakeOut()
    fake_rm = object()
    combo = _combo(0.05)
    _recompute_ev_window(live, combo, out, 0.02, 1000.0, fake_rm)
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == (live.matched, combo, fake_rm)
    assert kwargs == {"source": "live"}


def test_recompute_ev_window_does_not_execute_below_threshold(monkeypatch):
    import bot.ev_live as ev_live_mod
    calls = []
    monkeypatch.setattr(ev_live_mod.ev_executor, "execute_ev_opportunity",
                        lambda *a, **k: calls.append((a, k)))
    live = _FakeLive()
    out = _FakeOut()
    _recompute_ev_window(live, _combo(0.01), out, 0.02, 1000.0, object())
    assert calls == []


def test_recompute_ev_window_calls_the_executor_again_on_every_qualifying_tick(monkeypatch):
    """No de-dup logic lives in ev_live.py itself - ev_executor's own
    match_key+outcome dedup is what makes repeated calls across many WS
    ticks safe/cheap (see bot/ev_executor.py's has_executed check), so
    this function is expected to call it every time, not just once."""
    import bot.ev_live as ev_live_mod
    calls = []
    monkeypatch.setattr(ev_live_mod.ev_executor, "execute_ev_opportunity",
                        lambda *a, **k: calls.append((a, k)))
    live = _FakeLive()
    out = _FakeOut()
    fake_rm = object()
    _recompute_ev_window(live, _combo(0.05), out, 0.02, 1000.0, fake_rm)
    _recompute_ev_window(live, _combo(0.06), out, 0.02, 1010.0, fake_rm)
    assert len(calls) == 2


# --- live-CLV replacement: short-horizon post-bet snapshot, added
# 2026-09-22 (Michael: "clv for live game is very inaccurate... It should
# be a horizontal snapshot... after bet placed and how market is moved").
# Unlike the old "closing line" mechanism, this reads the SAME live
# in-memory venue_record/sharp_record objects a fixed delay after a real
# fill - test objects below carry real .sides dicts (not the bare
# _FakeLive used above) since these functions actually read them.


class _FakeVenueSide:
    def __init__(self, ask):
        self.ask = ask


class _FakeSharpQuote:
    def __init__(self, fair_prob, n_books):
        self.fair_prob = fair_prob
        self.n_books = n_books


class _SnapshotLive:
    """A minimal stand-in with real, MUTABLE .sides dicts (so a test can
    simulate "the price moved after the bet" by changing them between
    scheduling the snapshot and it firing)."""
    def __init__(self, venue_ask, sharp_fair_prob, sharp_n_books, outcome="bears"):
        venue_record = type("VR", (), {})()
        venue_record.sides = {outcome: _FakeVenueSide(venue_ask)}
        sharp_record = type("SR", (), {})()
        sharp_record.sides = {outcome: _FakeSharpQuote(sharp_fair_prob, sharp_n_books)}
        self.matched = type("M", (), {})()
        self.matched.venue_record = venue_record
        self.matched.sharp_record = sharp_record


def test_schedule_live_snapshot_is_a_noop_outside_a_running_event_loop():
    """Called synchronously (no event loop running) - must not raise or
    leak an undriven Task, mirroring bot/live_detector.py's identical
    get_running_loop() guard for its own delayed-follow-up scheduling."""
    live = _SnapshotLive(0.40, 0.50, 3)
    ev_live._schedule_live_snapshot(live, "bears", fill_id=1)  # must not raise


def test_schedule_live_snapshot_fires_one_task_per_configured_delay(monkeypatch):
    """Added 2026-09-22 (Michael: "for live clv do multiple not just
    60s") - a single fill schedules ONE independent snapshot per entry in
    config.EV_LIVE_SNAPSHOT_DELAYS_S, not one fixed delay."""
    monkeypatch.setattr(config, "EV_LIVE_SNAPSHOT_DELAYS_S", (5.0, 15.0, 45.0))
    scheduled_delays = []

    async def _fake_take(live, outcome, fill_id, delay):
        scheduled_delays.append(delay)

    monkeypatch.setattr(ev_live, "_take_live_snapshot", _fake_take)
    live = _SnapshotLive(0.40, 0.50, 3)

    async def _scenario():
        ev_live._schedule_live_snapshot(live, "bears", fill_id=1)
        await asyncio.sleep(0)  # let the scheduled tasks actually run

    asyncio.run(_scenario())
    assert sorted(scheduled_delays) == [5.0, 15.0, 45.0]


def test_take_live_snapshot_reads_current_state_after_the_delay(monkeypatch):
    """The core behavior: after its OWN delay, it reads whatever the live
    objects show AT THAT MOMENT (simulating real price movement in
    between), not what they showed when scheduled."""
    live = _SnapshotLive(venue_ask=0.40, sharp_fair_prob=0.50, sharp_n_books=3)

    recorded = {}
    monkeypatch.setattr(
        ev_live.db, "record_live_snapshot",
        lambda fill_id, delay, ts, ask, fair_prob, n_books: recorded.update(
            fill_id=fill_id, delay=delay, ask=ask, fair_prob=fair_prob, n_books=n_books))

    async def _scenario():
        task = asyncio.ensure_future(
            ev_live._take_live_snapshot(live, "bears", fill_id=99, delay=0.01))
        await asyncio.sleep(0)  # let the task start and reach its sleep
        # Simulate the market moving AFTER the bet, before the snapshot fires.
        live.matched.venue_record.sides["bears"].ask = 0.55
        live.matched.sharp_record.sides["bears"] = _FakeSharpQuote(0.62, 4)
        await task

    asyncio.run(_scenario())
    assert recorded["fill_id"] == 99
    assert recorded["delay"] == 0.01
    assert recorded["ask"] == 0.55       # the POST-movement value, not 0.40
    assert recorded["fair_prob"] == 0.62  # the POST-movement value, not 0.50
    assert recorded["n_books"] == 4


def test_take_live_snapshot_handles_a_missing_outcome_without_crashing(monkeypatch):
    live = _SnapshotLive(0.40, 0.50, 3, outcome="bears")
    recorded = {}
    monkeypatch.setattr(
        ev_live.db, "record_live_snapshot",
        lambda fill_id, delay, ts, ask, fair_prob, n_books: recorded.update(
            ask=ask, fair_prob=fair_prob, n_books=n_books))
    asyncio.run(ev_live._take_live_snapshot(live, "panthers", fill_id=1, delay=0.01))  # never quoted
    assert recorded == {"ask": None, "fair_prob": None, "n_books": None}


def test_take_live_snapshot_a_db_write_failure_does_not_raise(monkeypatch):
    live = _SnapshotLive(0.40, 0.50, 3)
    def _boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(ev_live.db, "record_live_snapshot", _boom)
    asyncio.run(ev_live._take_live_snapshot(live, "bears", fill_id=1, delay=0.01))  # must not raise


def test_recompute_ev_window_schedules_a_snapshot_only_when_a_real_fill_id_comes_back(monkeypatch):
    """_recompute_ev_window itself must only ever schedule a snapshot when
    execute_ev_opportunity actually reports a fill_id (a real fill) - a
    dry-run/no-fill/None result must never schedule one."""
    scheduled = []
    monkeypatch.setattr(ev_live, "_schedule_live_snapshot",
                        lambda live, outcome, fill_id: scheduled.append((outcome, fill_id)))
    live = _FakeLive()
    out = _FakeOut()
    combo = _combo(0.05)

    monkeypatch.setattr(ev_live.ev_executor, "execute_ev_opportunity",
                        lambda *a, **k: {"status": "filled", "fill_price": 0.4, "fill_id": 77})
    _recompute_ev_window(live, combo, out, 0.02, 1000.0, object())
    assert scheduled == [("bears", 77)]

    scheduled.clear()
    monkeypatch.setattr(ev_live.ev_executor, "execute_ev_opportunity", lambda *a, **k: None)
    _recompute_ev_window(live, combo, out, 0.02, 1010.0, object())
    assert scheduled == []


# --- the "live-only" targeting layer (added 2026-09-13) ---------------------


import bot.ev_live as ev_live  # noqa: E402


def _sgo_quote(odds, **extra):
    entry = {"odds": odds}
    entry.update(extra)
    return entry


def _sgo_event(event_id="evt1", away_name="Chicago Bears", home_name="Carolina Panthers",
              starts_at="2026-09-13T17:00:00.000Z", books=("pinnacle", "circa")):
    # books default matches sharp_ingest.SHARP_BOOKS's real set (swapped
    # 2026-09-15 from free-tier retail books once Pro access was confirmed
    # live) - _refresh_one_event_family() calls normalize_sharp_*() with
    # SHARP_BOOKS itself, not a test-injected list, so this fixture must
    # use real sharp book names or every consensus silently comes back
    # empty (exactly what broke here when SHARP_BOOKS was swapped).
    odds = {
        "points-home-game-ml-home": {"byBookmaker": {b: _sgo_quote(-120) for b in books}},
        "points-away-game-ml-away": {"byBookmaker": {b: _sgo_quote(+110) for b in books}},
        "points-home-game-sp-home": {"bookSpread": "-2.5",
                                     "byBookmaker": {b: _sgo_quote(-110, spread="-2.5") for b in books}},
        "points-away-game-sp-away": {"bookSpread": "2.5",
                                     "byBookmaker": {b: _sgo_quote(-110, spread="2.5") for b in books}},
        "points-all-game-ou-over": {"bookOverUnder": "44.5",
                                    "byBookmaker": {b: _sgo_quote(-110, overUnder="44.5") for b in books}},
        "points-all-game-ou-under": {"bookOverUnder": "44.5",
                                     "byBookmaker": {b: _sgo_quote(-110, overUnder="44.5") for b in books}},
    }
    return {
        "eventID": event_id,
        "status": {"startsAt": starts_at},
        "teams": {"away": {"names": {"long": away_name}}, "home": {"names": {"long": home_name}}},
        "odds": odds,
    }


def test_refresh_one_event_family_game():
    fresh = ev_live._refresh_one_event_family(_sgo_event(), "nfl", "game")
    assert set(fresh.keys()) == {"nflgame|2026-09-13|bears-panthers"}


def test_refresh_one_event_family_total():
    fresh = ev_live._refresh_one_event_family(_sgo_event(), "nfl", "total")
    assert len(fresh) == 1
    (record,) = fresh.values()
    assert record.line == 44.5


def test_refresh_one_event_family_spread_returns_two_records():
    fresh = ev_live._refresh_one_event_family(_sgo_event(), "nfl", "spread")
    assert len(fresh) == 2  # one per team
    teams = {r.team for r in fresh.values()}
    assert teams == {"bears", "panthers"}


def test_refresh_one_event_family_unknown_family_returns_empty():
    assert ev_live._refresh_one_event_family(_sgo_event(), "nfl", "overtime") == {}


def test_build_dispatch_maps_only_registers_each_live_items_own_venue():
    g_kalshi = LiveEvGame(_matched_game("kalshi"))
    g_poly = LiveEvGame(_matched_game("polymarket_us"))
    by_kalshi, by_pm = ev_live._build_dispatch_maps([g_kalshi, g_poly])
    assert set(by_kalshi.keys()) == {"kalshi-bears", "kalshi-panthers"}
    assert set(by_pm.keys()) == {"polymarket_us-bears"}


def _game_pair(key, away="bears", home="panthers"):
    """One Kalshi venue record + one matching sharp record, sharing `key`."""
    venue_sides = {
        away: GameSide(away, f"kalshi-{away}-{key}", None, 0.4, "t"),
        home: GameSide(home, f"kalshi-{home}-{key}", None, 0.6, "t"),
    }
    venue = NormalizedGame(venue="kalshi", sport="nfl", game_date=date(2026, 9, 13),
                           away=away, home=home, event_ref="kalshi", sides=venue_sides,
                           match_key=key, game_key=key)
    sharp_sides = {away: SharpQuote(away, 0.5, 3), home: SharpQuote(home, 0.5, 3)}
    sharp = NormalizedSharpGame(sport="nfl", game_date=date(2026, 9, 13), away=away,
                                home=home, event_ref="sgo", sides=sharp_sides,
                                match_key=key, game_key=key)
    return venue, sharp


class _EmptyCatalog:
    kalshi = []
    polymarket = []


class _EmptySharpResult:
    records = []


def test_build_live_candidates_filters_to_only_currently_live_matches(monkeypatch):
    live_venue, live_sharp = _game_pair("live-game")
    dead_venue, dead_sharp = _game_pair("not-live-game", away="eagles", home="cowboys")

    class _FakeCatalog:
        kalshi = [live_venue, dead_venue]
        polymarket = []

    class _FakeSharpResult:
        records = [live_sharp, dead_sharp]

    monkeypatch.setitem(
        ev_live._VENUE_INGEST, ("nfl", "game"),
        lambda relevant_match_keys=None: _FakeCatalog())
    monkeypatch.setitem(ev_live._SHARP_INGEST, "game", lambda sport: _FakeSharpResult())
    for key in list(ev_live._VENUE_INGEST):
        if key != ("nfl", "game"):
            monkeypatch.setitem(
                ev_live._VENUE_INGEST, key,
                lambda relevant_match_keys=None: _EmptyCatalog())
    for fam in list(ev_live._SHARP_INGEST):
        if fam != "game":
            monkeypatch.setitem(ev_live._SHARP_INGEST, fam, lambda sport: _EmptySharpResult())

    monkeypatch.setattr(
        ev_live.ev_liveness, "is_live",
        lambda matched: matched.match_key == "live-game")

    live_things = ev_live._build_live_candidates()
    assert len(live_things) == 1
    assert live_things[0].matched.match_key == "live-game"


def test_tennis_match_family_reuses_live_ev_game():
    # Tennis's "match" family is structurally identical to moneyline
    # (one event, two priceable outcomes) - it deliberately reuses
    # LiveEvGame rather than a near-duplicate class. See
    # LiveEvGame.update_polymarket's price_source-based long/short lookup
    # for why that reuse is actually correct for tennis, not just NFL/CFB.
    assert _LIVE_CLASS["match"] is LiveEvGame
