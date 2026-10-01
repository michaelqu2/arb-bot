"""
NFL live-detector wiring tests — added 2026-09-13 alongside wiring NFL
into bot/live_detector.py's real-time streaming. The underlying state
machine (_recompute_window, the stale-size reset, direction-aware
open/close) is already covered exhaustively by test_live_detector.py's
MLB tests and is shared code, not re-derived here — these tests target
what's actually NEW: did each LiveNfl* class wire its own
update_kalshi/update_polymarket correctly, including the one NFL-specific
gotcha (spread's cover_is_long decode) and overtime's no-`line` shape
(unlike CFB's ladder-shaped overtime).
"""

import io
import json
from datetime import date

from bot.nfl_ingest import (GameSide, NormalizedGame, NormalizedSpread,
                            NormalizedTeamTotal, NormalizedTotal,
                            NormalizedOvertime, SpreadSide, TotalSide)
from bot.nfl_matcher import (MatchedGame, MatchedOvertime, MatchedSpread,
                             MatchedTeamTotal, MatchedTotal)
from bot.kalshi_orderbook import OrderBook as KalshiBook
from bot.live_detector import (
    LiveNflGame, LiveNflOvertime, LiveNflSpread, LiveNflTeamTotal,
    LiveNflTotal, build_live_nfl_games, build_live_nfl_overtimes,
    build_live_nfl_spreads, build_live_nfl_team_totals, build_live_nfl_totals,
)
from bot.polymarket_orderbook import OrderBook as PMBook


def _matched_game():
    def ng(venue):
        sides = {
            "panthers": GameSide("panthers", f"{venue}-car", None, None, "t"),
            "bears": GameSide("bears", f"{venue}-chi", None, None, "t"),
        }
        return NormalizedGame(venue=venue, sport="nfl", game_date=date(2026, 9, 13),
                              away="bears", home="panthers", event_ref=venue,
                              sides=sides, match_key="k",
                              game_key="nfl|2026-09-13|bears@panthers")
    return MatchedGame(match_key="k", game_date=date(2026, 9, 13),
                       away="bears", home="panthers",
                       kalshi=ng("kalshi"), polymarket=ng("polymarket_us"), flags=[])


def test_nfl_game_init_discards_ingest_time_kalshi_ask_size():
    matched = _matched_game()
    matched.kalshi.sides["panthers"].ask_size = 99999.5
    g = LiveNflGame(matched)
    assert g.matched.kalshi.sides["panthers"].ask_size is None
    assert g.matched.kalshi.sides["bears"].ask_size is None


def test_nfl_game_update_kalshi_sets_the_right_side():
    g = LiveNflGame(_matched_game())
    book = KalshiBook(g.kalshi_away_ticker)
    book.apply_snapshot({"market_ticker": g.kalshi_away_ticker,
                         "yes": [[40, 100]], "no": [[58, 30]]}, seq=1)
    g.update_kalshi(g.kalshi_away_ticker, book)
    assert g.matched.kalshi.sides["bears"].ask == 0.42
    assert g.matched.kalshi.sides["bears"].ask_size == 30
    assert g.matched.kalshi.sides["panthers"].ask is None


def test_nfl_game_update_polymarket_sets_both_sides():
    g = LiveNflGame(_matched_game())
    book = PMBook(g.pm_slug)
    book.apply({"marketSlug": g.pm_slug,
               "bids": [{"px": {"value": "0.4300"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.4500"}, "qty": "20.0"}]})
    g.update_polymarket(book)
    assert g.matched.polymarket.sides["bears"].ask == 0.45
    assert g.matched.polymarket.sides["panthers"].ask == 0.57


def test_nfl_game_recompute_opens_and_closes_a_window():
    g = LiveNflGame(_matched_game())
    g.matched.kalshi.sides["bears"].ask = 0.40
    g.matched.kalshi.sides["panthers"].ask = 0.90
    g.matched.polymarket.sides["bears"].ask = 0.90
    g.matched.polymarket.sides["panthers"].ask = 0.40
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    assert g.window_open_since == 100.0

    g.matched.polymarket.sides["panthers"].ask = 0.90  # edge collapses
    g.recompute(out, threshold=0.03, now=120.0)
    assert g.window_open_since is None
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l["kind"] for l in lines] == ["open", "close"]


def test_build_live_nfl_games_wraps_each_matched_game():
    games = build_live_nfl_games([_matched_game(), _matched_game()])
    assert len(games) == 2
    assert all(isinstance(g, LiveNflGame) for g in games)


def _matched_total():
    def side(venue, s):
        return TotalSide(side=s, ref=f"{venue}-{s}", bid=None, ask=None, price_source="t")
    def nt(venue):
        return NormalizedTotal(venue=venue, sport="nfl", game_date=date(2026, 9, 13),
                               away="bears", home="panthers", line=57.5,
                               event_ref=venue, sides={"over": side(venue, "over"),
                                                       "under": side(venue, "under")},
                               match_key="k", game_key="nfltotal|k")
    return MatchedTotal(match_key="k", game_date=date(2026, 9, 13),
                        away="bears", home="panthers", line=57.5,
                        kalshi=nt("kalshi"), polymarket=nt("polymarket_us"), flags=[])


def test_nfl_total_update_kalshi_sets_both_sides_from_one_book():
    t = LiveNflTotal(_matched_total())
    book = KalshiBook(t.kalshi_ticker)
    book.apply_snapshot({"market_ticker": t.kalshi_ticker,
                         "yes": [[48, 10]], "no": [[53, 5]]}, seq=1)
    t.update_kalshi(t.kalshi_ticker, book)
    assert t.matched.kalshi.sides["over"].ask == 0.47
    assert t.matched.kalshi.sides["under"].ask == 0.52


def test_build_live_nfl_totals_wraps_each_matched_total():
    totals = build_live_nfl_totals([_matched_total(), _matched_total()])
    assert len(totals) == 2
    assert all(isinstance(t, LiveNflTotal) for t in totals)


def _matched_spread(cover_is_long):
    def side(venue, s):
        return SpreadSide(side=s, ref=f"{venue}-{s}", bid=None, ask=None, price_source="t")
    def ns(venue):
        kwargs = {"cover_is_long": cover_is_long} if venue == "polymarket_us" else {}
        return NormalizedSpread(venue=venue, sport="nfl", game_date=date(2026, 9, 13),
                                away="bears", home="panthers", team="panthers",
                                line=16.5, event_ref=venue,
                                sides={"cover": side(venue, "cover"),
                                      "no_cover": side(venue, "no_cover")},
                                match_key="k", game_key="nflspread|k", **kwargs)
    return MatchedSpread(match_key="k", game_date=date(2026, 9, 13),
                         away="bears", home="panthers", team="panthers", line=16.5,
                         kalshi=ns("kalshi"), polymarket=ns("polymarket_us"), flags=[])


def test_nfl_spread_update_polymarket_when_cover_is_the_long_side():
    s = LiveNflSpread(_matched_spread(cover_is_long=True))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.6000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.6200"}, "qty": "5.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["cover"].ask == 0.62      # long
    assert s.matched.polymarket.sides["no_cover"].ask == 0.4    # 1 - long_bid


def test_nfl_spread_update_polymarket_when_cover_is_the_short_side():
    s = LiveNflSpread(_matched_spread(cover_is_long=False))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.6000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.6200"}, "qty": "5.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["no_cover"].ask == 0.62   # long
    assert s.matched.polymarket.sides["cover"].ask == 0.4       # 1 - long_bid


def test_build_live_nfl_spreads_wraps_each_matched_spread():
    spreads = build_live_nfl_spreads([_matched_spread(True), _matched_spread(False)])
    assert len(spreads) == 2
    assert all(isinstance(s, LiveNflSpread) for s in spreads)


def _matched_team_total():
    def side(venue, s):
        return SpreadSide(side=s, ref=f"{venue}-{s}", bid=None, ask=None, price_source="t")
    def ntt(venue):
        return NormalizedTeamTotal(venue=venue, sport="nfl", game_date=date(2026, 9, 13),
                                   away="bears", home="panthers", team="panthers",
                                   line=17.5, event_ref=venue,
                                   sides={"yes": side(venue, "yes"), "no": side(venue, "no")},
                                   match_key="k", game_key="nflteamtotal|k")
    return MatchedTeamTotal(match_key="k", game_date=date(2026, 9, 13),
                            away="bears", home="panthers", team="panthers", line=17.5,
                            kalshi=ntt("kalshi"), polymarket=ntt("polymarket_us"), flags=[])


def test_nfl_team_total_update_polymarket_long_is_always_yes():
    tt = LiveNflTeamTotal(_matched_team_total())
    book = PMBook(tt.pm_slug)
    book.apply({"marketSlug": tt.pm_slug,
               "bids": [{"px": {"value": "0.4400"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.4700"}, "qty": "5.0"}]})
    tt.update_polymarket(book)
    assert tt.matched.polymarket.sides["yes"].ask == 0.47
    assert tt.matched.polymarket.sides["no"].ask == 0.56


def test_build_live_nfl_team_totals_wraps_each_matched_team_total():
    tts = build_live_nfl_team_totals([_matched_team_total(), _matched_team_total()])
    assert len(tts) == 2
    assert all(isinstance(t, LiveNflTeamTotal) for t in tts)


def _matched_overtime():
    """NO `line` field - unlike CFB's ladder-shaped overtime, NFL
    overtime is a single yes/no proposition (see bot/nfl_ingest.py)."""
    def side(venue, s):
        return SpreadSide(side=s, ref=f"{venue}-{s}", bid=None, ask=None, price_source="t")
    def no(venue):
        return NormalizedOvertime(venue=venue, sport="nfl", game_date=date(2026, 9, 13),
                                  away="bears", home="panthers",
                                  event_ref=venue,
                                  sides={"yes": side(venue, "yes"), "no": side(venue, "no")},
                                  match_key="k", game_key="nflot|k")
    return MatchedOvertime(match_key="k", game_date=date(2026, 9, 13),
                           away="bears", home="panthers",
                           kalshi=no("kalshi"), polymarket=no("polymarket_us"), flags=[])


def test_nfl_overtime_has_no_line_field():
    matched = _matched_overtime()
    assert not hasattr(matched, "line")
    assert not hasattr(matched.kalshi, "line")


def test_nfl_overtime_update_kalshi_sets_both_sides():
    ot = LiveNflOvertime(_matched_overtime())
    book = KalshiBook(ot.kalshi_ticker)
    book.apply_snapshot({"market_ticker": ot.kalshi_ticker,
                         "yes": [[12, 10]], "no": [[90, 5]]}, seq=1)
    ot.update_kalshi(ot.kalshi_ticker, book)
    assert ot.matched.kalshi.sides["yes"].ask == 0.1
    assert ot.matched.kalshi.sides["no"].ask == 0.88


def test_build_live_nfl_overtimes_wraps_each_matched_overtime():
    ots = build_live_nfl_overtimes([_matched_overtime(), _matched_overtime()])
    assert len(ots) == 2
    assert all(isinstance(o, LiveNflOvertime) for o in ots)
