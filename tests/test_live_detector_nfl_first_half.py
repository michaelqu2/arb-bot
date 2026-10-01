"""
NFL 1st Half live-detector wiring tests — added 2026-09-13 alongside
wiring NFL 1st Half (winner/spread/total/team_total) into
bot/live_detector.py's real-time streaming, closing the real coverage gap
found that day: bot/main.py's REST polling loop had grown to a ~2-minute
full cycle across ~35 market families while this fast WebSocket path
still only watched the original 11 (MLB's 6 + NFL's 5 full-game), leaving
CFB, NFL 1st Half, and NFL quarters/2nd-half with no real-time coverage
at all.

Same scope discipline as test_live_detector_nfl.py: the shared window
state machine (_recompute_window, the stale-size reset, direction-aware
open/close) is already covered exhaustively by test_live_detector.py's
MLB tests and isn't re-derived here — these tests target only what's
actually NEW: did each LiveNflFirstHalf* class wire its own
update_kalshi/update_polymarket correctly, including spread's
cover_is_long decode in both orientations.
"""

import io
import json
from datetime import date

from bot.nfl_ingest import (NormalizedFirstHalfSpread, NormalizedFirstHalfTeamTotal,
                            NormalizedFirstHalfTotal, NormalizedFirstHalfWinner,
                            SpreadSide, TotalSide)
from bot.nfl_matcher import (MatchedFirstHalfSpread, MatchedFirstHalfTeamTotal,
                             MatchedFirstHalfTotal, MatchedFirstHalfWinner)
from bot.kalshi_orderbook import OrderBook as KalshiBook
from bot.live_detector import (
    LiveNflFirstHalfSpread, LiveNflFirstHalfTeamTotal, LiveNflFirstHalfTotal,
    LiveNflFirstHalfWinner, build_live_nfl_first_half_spreads,
    build_live_nfl_first_half_team_totals, build_live_nfl_first_half_totals,
    build_live_nfl_first_half_winners,
)
from bot.polymarket_orderbook import OrderBook as PMBook


def _side(venue, s):
    return SpreadSide(side=s, ref=f"{venue}-{s}", bid=None, ask=None, price_source="t")


def _matched_winner():
    def nw(venue):
        return NormalizedFirstHalfWinner(
            venue=venue, sport="nfl", game_date=date(2026, 9, 13),
            away="bears", home="panthers", outcome="bears", event_ref=venue,
            sides={"yes": _side(venue, "yes"), "no": _side(venue, "no")},
            match_key="k", game_key="nfl1hwin|k")
    return MatchedFirstHalfWinner(match_key="k", game_date=date(2026, 9, 13),
                                  away="bears", home="panthers", outcome="bears",
                                  kalshi=nw("kalshi"), polymarket=nw("polymarket_us"),
                                  flags=[])


def test_1h_winner_init_discards_ingest_time_kalshi_ask_size():
    matched = _matched_winner()
    matched.kalshi.sides["yes"].ask_size = 99999.5
    w = LiveNflFirstHalfWinner(matched)
    assert w.matched.kalshi.sides["yes"].ask_size is None


def test_1h_winner_update_kalshi_sets_both_sides():
    w = LiveNflFirstHalfWinner(_matched_winner())
    book = KalshiBook(w.kalshi_ticker)
    book.apply_snapshot({"market_ticker": w.kalshi_ticker,
                         "yes": [[55, 10]], "no": [[47, 5]]}, seq=1)
    w.update_kalshi(w.kalshi_ticker, book)
    assert w.matched.kalshi.sides["yes"].ask == 0.53
    assert w.matched.kalshi.sides["no"].ask == 0.45


def test_1h_winner_update_polymarket_long_is_always_yes():
    w = LiveNflFirstHalfWinner(_matched_winner())
    book = PMBook(w.pm_slug)
    book.apply({"marketSlug": w.pm_slug,
               "bids": [{"px": {"value": "0.5000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.5300"}, "qty": "5.0"}]})
    w.update_polymarket(book)
    assert w.matched.polymarket.sides["yes"].ask == 0.53
    assert w.matched.polymarket.sides["no"].ask == 0.5


def test_build_live_nfl_first_half_winners_wraps_each_matched():
    ws = build_live_nfl_first_half_winners([_matched_winner(), _matched_winner()])
    assert len(ws) == 2
    assert all(isinstance(w, LiveNflFirstHalfWinner) for w in ws)


def _matched_spread(cover_is_long):
    def ns(venue):
        kwargs = {"cover_is_long": cover_is_long} if venue == "polymarket_us" else {}
        return NormalizedFirstHalfSpread(
            venue=venue, sport="nfl", game_date=date(2026, 9, 13),
            away="bears", home="panthers", team="panthers", line=6.5,
            event_ref=venue,
            sides={"cover": _side(venue, "cover"), "no_cover": _side(venue, "no_cover")},
            match_key="k", game_key="nfl1hspread|k", **kwargs)
    return MatchedFirstHalfSpread(match_key="k", game_date=date(2026, 9, 13),
                                  away="bears", home="panthers", team="panthers",
                                  line=6.5, kalshi=ns("kalshi"),
                                  polymarket=ns("polymarket_us"), flags=[])


def test_1h_spread_update_polymarket_when_cover_is_the_long_side():
    s = LiveNflFirstHalfSpread(_matched_spread(cover_is_long=True))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.6000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.6200"}, "qty": "5.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["cover"].ask == 0.62
    assert s.matched.polymarket.sides["no_cover"].ask == 0.4


def test_1h_spread_update_polymarket_when_cover_is_the_short_side():
    s = LiveNflFirstHalfSpread(_matched_spread(cover_is_long=False))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.6000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.6200"}, "qty": "5.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["no_cover"].ask == 0.62
    assert s.matched.polymarket.sides["cover"].ask == 0.4


def test_1h_spread_update_kalshi_sets_both_sides():
    s = LiveNflFirstHalfSpread(_matched_spread(True))
    book = KalshiBook(s.kalshi_ticker)
    book.apply_snapshot({"market_ticker": s.kalshi_ticker,
                         "yes": [[60, 10]], "no": [[42, 5]]}, seq=1)
    s.update_kalshi(s.kalshi_ticker, book)
    assert s.matched.kalshi.sides["cover"].ask == 0.58
    assert s.matched.kalshi.sides["no_cover"].ask == 0.40


def test_build_live_nfl_first_half_spreads_wraps_each_matched():
    ss = build_live_nfl_first_half_spreads([_matched_spread(True), _matched_spread(False)])
    assert len(ss) == 2
    assert all(isinstance(s, LiveNflFirstHalfSpread) for s in ss)


def _matched_total():
    def side(venue, s):
        return TotalSide(side=s, ref=f"{venue}-{s}", bid=None, ask=None, price_source="t")
    def nt(venue):
        return NormalizedFirstHalfTotal(
            venue=venue, sport="nfl", game_date=date(2026, 9, 13),
            away="bears", home="panthers", line=23.5, event_ref=venue,
            sides={"over": side(venue, "over"), "under": side(venue, "under")},
            match_key="k", game_key="nfl1htotal|k")
    return MatchedFirstHalfTotal(match_key="k", game_date=date(2026, 9, 13),
                                 away="bears", home="panthers", line=23.5,
                                 kalshi=nt("kalshi"), polymarket=nt("polymarket_us"),
                                 flags=[])


def test_1h_total_update_kalshi_sets_both_sides_from_one_book():
    t = LiveNflFirstHalfTotal(_matched_total())
    book = KalshiBook(t.kalshi_ticker)
    book.apply_snapshot({"market_ticker": t.kalshi_ticker,
                         "yes": [[48, 10]], "no": [[53, 5]]}, seq=1)
    t.update_kalshi(t.kalshi_ticker, book)
    assert t.matched.kalshi.sides["over"].ask == 0.47
    assert t.matched.kalshi.sides["under"].ask == 0.52


def test_1h_total_update_polymarket_over_is_long():
    t = LiveNflFirstHalfTotal(_matched_total())
    book = PMBook(t.pm_slug)
    book.apply({"marketSlug": t.pm_slug,
               "bids": [{"px": {"value": "0.5000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.5400"}, "qty": "5.0"}]})
    t.update_polymarket(book)
    assert t.matched.polymarket.sides["over"].ask == 0.54
    assert t.matched.polymarket.sides["under"].ask == 0.5


def test_build_live_nfl_first_half_totals_wraps_each_matched():
    ts = build_live_nfl_first_half_totals([_matched_total(), _matched_total()])
    assert len(ts) == 2
    assert all(isinstance(t, LiveNflFirstHalfTotal) for t in ts)


def _matched_team_total():
    def ntt(venue):
        return NormalizedFirstHalfTeamTotal(
            venue=venue, sport="nfl", game_date=date(2026, 9, 13),
            away="bears", home="panthers", team="panthers", line=10.5,
            event_ref=venue,
            sides={"yes": _side(venue, "yes"), "no": _side(venue, "no")},
            match_key="k", game_key="nfl1hteamtotal|k")
    return MatchedFirstHalfTeamTotal(match_key="k", game_date=date(2026, 9, 13),
                                     away="bears", home="panthers", team="panthers",
                                     line=10.5, kalshi=ntt("kalshi"),
                                     polymarket=ntt("polymarket_us"), flags=[])


def test_1h_team_total_update_polymarket_long_is_always_yes():
    tt = LiveNflFirstHalfTeamTotal(_matched_team_total())
    book = PMBook(tt.pm_slug)
    book.apply({"marketSlug": tt.pm_slug,
               "bids": [{"px": {"value": "0.4400"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.4700"}, "qty": "5.0"}]})
    tt.update_polymarket(book)
    assert tt.matched.polymarket.sides["yes"].ask == 0.47
    assert tt.matched.polymarket.sides["no"].ask == 0.56


def test_build_live_nfl_first_half_team_totals_wraps_each_matched():
    tts = build_live_nfl_first_half_team_totals(
        [_matched_team_total(), _matched_team_total()])
    assert len(tts) == 2
    assert all(isinstance(t, LiveNflFirstHalfTeamTotal) for t in tts)


def test_1h_winner_recompute_opens_and_closes_a_window():
    w = LiveNflFirstHalfWinner(_matched_winner())
    w.matched.kalshi.sides["yes"].ask = 0.30
    w.matched.kalshi.sides["no"].ask = 0.65
    w.matched.polymarket.sides["yes"].ask = 0.65
    w.matched.polymarket.sides["no"].ask = 0.30
    out = io.StringIO()
    w.recompute(out, threshold=0.03, now=100.0)
    assert w.window_open_since == 100.0

    w.matched.polymarket.sides["yes"].ask = 0.65
    w.matched.polymarket.sides["no"].ask = 0.65
    w.recompute(out, threshold=0.03, now=120.0)
    assert w.window_open_since is None
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l["kind"] for l in lines] == ["open", "close"]
