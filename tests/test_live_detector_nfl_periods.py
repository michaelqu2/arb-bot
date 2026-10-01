"""
NFL Quarters (1st-4th) + 2nd Half live-detector wiring tests — added
2026-09-13 alongside wiring bot/nfl_periods.py into
bot/live_detector.py's real-time streaming, closing the real coverage gap
found that day (see test_live_detector_nfl_first_half.py's module note
for the full context).

bot/nfl_periods.py is ONE parametrized module rather than five
near-duplicate families, and LivePeriodWinner/Spread/Total follow that
same discipline (see live_detector.py's own module note above them) - so
these tests are parametrized across all five periods for the shared
cases, same pattern tests/test_nfl_periods.py itself uses, rather than
hand-copying one test five times. The shared window state machine is
already covered exhaustively by test_live_detector.py's MLB tests and
isn't re-derived here.
"""

import io
import json
from datetime import date

import pytest

from bot.nfl_ingest import SpreadSide, TotalSide
from bot.nfl_periods import (
    PERIODS, MatchedPeriodSpread, MatchedPeriodTotal, MatchedPeriodWinner,
    NormalizedPeriodSpread, NormalizedPeriodTotal, NormalizedPeriodWinner,
)
from bot.kalshi_orderbook import OrderBook as KalshiBook
from bot.live_detector import (
    LivePeriodSpread, LivePeriodTotal, LivePeriodWinner,
    build_live_period_spreads, build_live_period_totals, build_live_period_winners,
)
from bot.polymarket_orderbook import OrderBook as PMBook

ALL_PERIODS = list(PERIODS.keys())


def _side(venue, s):
    return SpreadSide(side=s, ref=f"{venue}-{s}", bid=None, ask=None, price_source="t")


def _matched_winner(period):
    def nw(venue):
        return NormalizedPeriodWinner(
            venue=venue, sport="nfl", period=period, game_date=date(2026, 9, 13),
            away="bears", home="panthers", outcome="bears", event_ref=venue,
            sides={"yes": _side(venue, "yes"), "no": _side(venue, "no")},
            match_key="k", game_key=f"nfl{period}win|k")
    return MatchedPeriodWinner(period=period, match_key="k", game_date=date(2026, 9, 13),
                               away="bears", home="panthers", outcome="bears",
                               kalshi=nw("kalshi"), polymarket=nw("polymarket_us"),
                               flags=[])


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_period_winner_init_discards_ingest_time_kalshi_ask_size(period):
    matched = _matched_winner(period)
    matched.kalshi.sides["yes"].ask_size = 99999.5
    w = LivePeriodWinner(matched)
    assert w.matched.kalshi.sides["yes"].ask_size is None


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_period_winner_update_kalshi_sets_both_sides(period):
    w = LivePeriodWinner(_matched_winner(period))
    book = KalshiBook(w.kalshi_ticker)
    book.apply_snapshot({"market_ticker": w.kalshi_ticker,
                         "yes": [[55, 10]], "no": [[47, 5]]}, seq=1)
    w.update_kalshi(w.kalshi_ticker, book)
    assert w.matched.kalshi.sides["yes"].ask == 0.53
    assert w.matched.kalshi.sides["no"].ask == 0.45


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_period_winner_update_polymarket_long_is_always_yes(period):
    w = LivePeriodWinner(_matched_winner(period))
    book = PMBook(w.pm_slug)
    book.apply({"marketSlug": w.pm_slug,
               "bids": [{"px": {"value": "0.5000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.5300"}, "qty": "5.0"}]})
    w.update_polymarket(book)
    assert w.matched.polymarket.sides["yes"].ask == 0.53
    assert w.matched.polymarket.sides["no"].ask == 0.5


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_period_winner_recompute_carries_the_right_period(period):
    """recompute() must call nfl_periods.period_winner_flags with THIS
    object's own period, not a hardcoded one - the concrete risk a
    parametrized wrapper class introduces that a hand-written one-family
    class can't have. Forcing a live disagreement and checking a
    DISAGREEMENT flag actually appears proves the right period's wording
    table was consulted, not just that recompute() ran without crashing."""
    w = LivePeriodWinner(_matched_winner(period))
    w.matched.kalshi.sides["yes"].ask = 0.30
    w.matched.kalshi.sides["no"].ask = 0.65
    w.matched.polymarket.sides["yes"].ask = 0.65
    w.matched.polymarket.sides["no"].ask = 0.30
    out = io.StringIO()
    w.recompute(out, threshold=0.03, now=100.0)
    assert w.window_open_since == 100.0
    assert any("DISAGREEMENT" in f for f in w.matched.flags)


def test_build_live_period_winners_wraps_each_matched():
    ws = build_live_period_winners([_matched_winner("1q"), _matched_winner("2h")])
    assert len(ws) == 2
    assert all(isinstance(w, LivePeriodWinner) for w in ws)
    assert {w.matched.period for w in ws} == {"1q", "2h"}


def _matched_spread(period, cover_is_long):
    def ns(venue):
        kwargs = {"cover_is_long": cover_is_long} if venue == "polymarket_us" else {}
        return NormalizedPeriodSpread(
            venue=venue, sport="nfl", period=period, game_date=date(2026, 9, 13),
            away="bears", home="panthers", team="panthers", line=3.5,
            event_ref=venue,
            sides={"cover": _side(venue, "cover"), "no_cover": _side(venue, "no_cover")},
            match_key="k", game_key=f"nfl{period}spread|k", **kwargs)
    return MatchedPeriodSpread(period=period, match_key="k", game_date=date(2026, 9, 13),
                               away="bears", home="panthers", team="panthers",
                               line=3.5, kalshi=ns("kalshi"),
                               polymarket=ns("polymarket_us"), flags=[])


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_period_spread_update_polymarket_when_cover_is_the_long_side(period):
    s = LivePeriodSpread(_matched_spread(period, cover_is_long=True))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.6000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.6200"}, "qty": "5.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["cover"].ask == 0.62
    assert s.matched.polymarket.sides["no_cover"].ask == 0.4


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_period_spread_update_polymarket_when_cover_is_the_short_side(period):
    s = LivePeriodSpread(_matched_spread(period, cover_is_long=False))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.6000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.6200"}, "qty": "5.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["no_cover"].ask == 0.62
    assert s.matched.polymarket.sides["cover"].ask == 0.4


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_period_spread_update_kalshi_sets_both_sides(period):
    s = LivePeriodSpread(_matched_spread(period, True))
    book = KalshiBook(s.kalshi_ticker)
    book.apply_snapshot({"market_ticker": s.kalshi_ticker,
                         "yes": [[60, 10]], "no": [[42, 5]]}, seq=1)
    s.update_kalshi(s.kalshi_ticker, book)
    assert s.matched.kalshi.sides["cover"].ask == 0.58
    assert s.matched.kalshi.sides["no_cover"].ask == 0.40


def test_build_live_period_spreads_wraps_each_matched():
    ss = build_live_period_spreads(
        [_matched_spread("3q", True), _matched_spread("4q", False)])
    assert len(ss) == 2
    assert all(isinstance(s, LivePeriodSpread) for s in ss)


def _matched_total(period):
    def side(venue, s):
        return TotalSide(side=s, ref=f"{venue}-{s}", bid=None, ask=None, price_source="t")
    def nt(venue):
        return NormalizedPeriodTotal(
            venue=venue, sport="nfl", period=period, game_date=date(2026, 9, 13),
            away="bears", home="panthers", line=9.5, event_ref=venue,
            sides={"over": side(venue, "over"), "under": side(venue, "under")},
            match_key="k", game_key=f"nfl{period}total|k")
    return MatchedPeriodTotal(period=period, match_key="k", game_date=date(2026, 9, 13),
                              away="bears", home="panthers", line=9.5,
                              kalshi=nt("kalshi"), polymarket=nt("polymarket_us"),
                              flags=[])


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_period_total_update_kalshi_sets_both_sides_from_one_book(period):
    t = LivePeriodTotal(_matched_total(period))
    book = KalshiBook(t.kalshi_ticker)
    book.apply_snapshot({"market_ticker": t.kalshi_ticker,
                         "yes": [[48, 10]], "no": [[53, 5]]}, seq=1)
    t.update_kalshi(t.kalshi_ticker, book)
    assert t.matched.kalshi.sides["over"].ask == 0.47
    assert t.matched.kalshi.sides["under"].ask == 0.52


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_period_total_update_polymarket_over_is_long(period):
    t = LivePeriodTotal(_matched_total(period))
    book = PMBook(t.pm_slug)
    book.apply({"marketSlug": t.pm_slug,
               "bids": [{"px": {"value": "0.5000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.5400"}, "qty": "5.0"}]})
    t.update_polymarket(book)
    assert t.matched.polymarket.sides["over"].ask == 0.54
    assert t.matched.polymarket.sides["under"].ask == 0.5


def test_build_live_period_totals_wraps_each_matched():
    ts = build_live_period_totals([_matched_total("1q"), _matched_total("2q")])
    assert len(ts) == 2
    assert all(isinstance(t, LivePeriodTotal) for t in ts)
