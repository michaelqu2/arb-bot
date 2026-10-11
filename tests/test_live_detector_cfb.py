"""
CFB live-detector wiring tests — added 2026-09-13 alongside wiring CFB
into bot/live_detector.py's real-time streaming. The underlying state
machine (_recompute_window, the stale-size reset, direction-aware
open/close) is already covered exhaustively by test_live_detector.py's
MLB tests and is shared code, not re-derived here — these tests target
what's actually NEW: did each LiveCfb* class wire its own
update_kalshi/update_polymarket correctly, including the one CFB-specific
gotcha (spread's cover_is_long decode, identical risk to MLB's spread).
"""

import io
import json
from datetime import date

from bot.cfb_ingest import (GameSide, NormalizedGame, NormalizedSpread,
                            NormalizedTeamTotal, NormalizedTotal,
                            NormalizedOvertime, SpreadSide, TotalSide)
from bot.cfb_matcher import (MatchedGame, MatchedOvertime, MatchedSpread,
                             MatchedTeamTotal, MatchedTotal)
from bot.kalshi_orderbook import OrderBook as KalshiBook
from bot.live_detector import (
    LiveCfbGame, LiveCfbOvertime, LiveCfbSpread, LiveCfbTeamTotal,
    LiveCfbTotal, build_live_cfb_games, build_live_cfb_overtimes,
    build_live_cfb_spreads, build_live_cfb_team_totals, build_live_cfb_totals,
)
from bot.polymarket_orderbook import OrderBook as PMBook


def _matched_game():
    def ng(venue):
        sides = {
            "purdue": GameSide("purdue", f"{venue}-pur", None, None, "t"),
            "wake forest": GameSide("wake forest", f"{venue}-wake", None, None, "t"),
        }
        return NormalizedGame(venue=venue, sport="cfb", game_date=date(2026, 9, 12),
                              away="wake forest", home="purdue", event_ref=venue,
                              sides=sides, match_key="k",
                              game_key="cfb|2026-09-12|wake forest@purdue")
    return MatchedGame(match_key="k", game_date=date(2026, 9, 12),
                       away="wake forest", home="purdue",
                       kalshi=ng("kalshi"), polymarket=ng("polymarket_us"), flags=[])


def test_cfb_game_init_discards_ingest_time_kalshi_ask_size():
    matched = _matched_game()
    matched.kalshi.sides["purdue"].ask_size = 99999.5
    g = LiveCfbGame(matched)
    assert g.matched.kalshi.sides["purdue"].ask_size is None
    assert g.matched.kalshi.sides["wake forest"].ask_size is None


def test_cfb_game_update_kalshi_sets_the_right_side():
    g = LiveCfbGame(_matched_game())
    book = KalshiBook(g.kalshi_away_ticker)
    book.apply_snapshot({"market_ticker": g.kalshi_away_ticker,
                         "yes": [[40, 100]], "no": [[58, 30]]}, seq=1)
    g.update_kalshi(g.kalshi_away_ticker, book)
    assert g.matched.kalshi.sides["wake forest"].ask == 0.42
    assert g.matched.kalshi.sides["wake forest"].ask_size == 30
    assert g.matched.kalshi.sides["purdue"].ask is None


def test_cfb_game_update_polymarket_sets_both_sides():
    g = LiveCfbGame(_matched_game())
    book = PMBook(g.pm_slug)
    book.apply({"marketSlug": g.pm_slug,
                         "bids": [{"px": {"value": "0.4300"}, "qty": "10.0"}],
                         "offers": [{"px": {"value": "0.4500"}, "qty": "20.0"}]})
    g.update_polymarket(book)
    assert g.matched.polymarket.sides["wake forest"].ask == 0.45
    assert g.matched.polymarket.sides["purdue"].ask == 0.57


def test_cfb_game_recompute_opens_and_closes_a_window():
    g = LiveCfbGame(_matched_game())
    g.matched.kalshi.sides["wake forest"].ask = 0.40
    g.matched.kalshi.sides["purdue"].ask = 0.90
    g.matched.polymarket.sides["wake forest"].ask = 0.90
    g.matched.polymarket.sides["purdue"].ask = 0.40
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    assert g.window_open_since == 100.0

    g.matched.polymarket.sides["purdue"].ask = 0.90  # edge collapses
    g.recompute(out, threshold=0.03, now=120.0)
    assert g.window_open_since is None
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l["kind"] for l in lines] == ["open", "close"]


def test_build_live_cfb_games_wraps_each_matched_game():
    games = build_live_cfb_games([_matched_game(), _matched_game()])
    assert len(games) == 2
    assert all(isinstance(g, LiveCfbGame) for g in games)


def _matched_total():
    def side(venue, s):
        return TotalSide(side=s, ref=f"{venue}-{s}", bid=None, ask=None, price_source="t")
    def nt(venue):
        return NormalizedTotal(venue=venue, sport="cfb", game_date=date(2026, 9, 12),
                               away="wake forest", home="purdue", line=57.5,
                               event_ref=venue, sides={"over": side(venue, "over"),
                                                       "under": side(venue, "under")},
                               match_key="k", game_key="cfbtotal|k")
    return MatchedTotal(match_key="k", game_date=date(2026, 9, 12),
                        away="wake forest", home="purdue", line=57.5,
                        kalshi=nt("kalshi"), polymarket=nt("polymarket_us"), flags=[])


def test_cfb_total_update_kalshi_sets_both_sides_from_one_book():
    t = LiveCfbTotal(_matched_total())
    book = KalshiBook(t.kalshi_ticker)
    book.apply_snapshot({"market_ticker": t.kalshi_ticker,
                         "yes": [[48, 10]], "no": [[53, 5]]}, seq=1)
    t.update_kalshi(t.kalshi_ticker, book)
    assert t.matched.kalshi.sides["over"].ask == 0.47
    assert t.matched.kalshi.sides["under"].ask == 0.52


def test_build_live_cfb_totals_wraps_each_matched_total():
    totals = build_live_cfb_totals([_matched_total(), _matched_total()])
    assert len(totals) == 2
    assert all(isinstance(t, LiveCfbTotal) for t in totals)


def _matched_spread(cover_is_long):
    def side(venue, s):
        return SpreadSide(side=s, ref=f"{venue}-{s}", bid=None, ask=None, price_source="t")
    def ns(venue):
        kwargs = {"cover_is_long": cover_is_long} if venue == "polymarket_us" else {}
        return NormalizedSpread(venue=venue, sport="cfb", game_date=date(2026, 9, 12),
                                away="wake forest", home="purdue", team="purdue",
                                line=7.5, event_ref=venue,
                                sides={"cover": side(venue, "cover"),
                                      "no_cover": side(venue, "no_cover")},
                                match_key="k", game_key="cfbspread|k", **kwargs)
    return MatchedSpread(match_key="k", game_date=date(2026, 9, 12),
                         away="wake forest", home="purdue", team="purdue", line=7.5,
                         kalshi=ns("kalshi"), polymarket=ns("polymarket_us"), flags=[])


def test_cfb_spread_update_polymarket_when_cover_is_the_long_side():
    s = LiveCfbSpread(_matched_spread(cover_is_long=True))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
                         "bids": [{"px": {"value": "0.6000"}, "qty": "10.0"}],
                         "offers": [{"px": {"value": "0.6200"}, "qty": "5.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["cover"].ask == 0.62      # long
    assert s.matched.polymarket.sides["no_cover"].ask == 0.4    # 1 - long_bid


def test_cfb_spread_update_polymarket_when_cover_is_the_short_side():
    s = LiveCfbSpread(_matched_spread(cover_is_long=False))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
                         "bids": [{"px": {"value": "0.6000"}, "qty": "10.0"}],
                         "offers": [{"px": {"value": "0.6200"}, "qty": "5.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["no_cover"].ask == 0.62   # long
    assert s.matched.polymarket.sides["cover"].ask == 0.4       # 1 - long_bid


def test_build_live_cfb_spreads_wraps_each_matched_spread():
    spreads = build_live_cfb_spreads([_matched_spread(True), _matched_spread(False)])
    assert len(spreads) == 2
    assert all(isinstance(s, LiveCfbSpread) for s in spreads)


def _matched_team_total():
    def side(venue, s):
        return SpreadSide(side=s, ref=f"{venue}-{s}", bid=None, ask=None, price_source="t")
    def ntt(venue):
        return NormalizedTeamTotal(venue=venue, sport="cfb", game_date=date(2026, 9, 12),
                                   away="wake forest", home="purdue", team="purdue",
                                   line=17.5, event_ref=venue,
                                   sides={"yes": side(venue, "yes"), "no": side(venue, "no")},
                                   match_key="k", game_key="cfbteamtotal|k")
    return MatchedTeamTotal(match_key="k", game_date=date(2026, 9, 12),
                            away="wake forest", home="purdue", team="purdue", line=17.5,
                            kalshi=ntt("kalshi"), polymarket=ntt("polymarket_us"), flags=[])


def test_cfb_team_total_update_polymarket_long_is_always_yes():
    tt = LiveCfbTeamTotal(_matched_team_total())
    book = PMBook(tt.pm_slug)
    book.apply({"marketSlug": tt.pm_slug,
                         "bids": [{"px": {"value": "0.4400"}, "qty": "10.0"}],
                         "offers": [{"px": {"value": "0.4700"}, "qty": "5.0"}]})
    tt.update_polymarket(book)
    assert tt.matched.polymarket.sides["yes"].ask == 0.47
    assert tt.matched.polymarket.sides["no"].ask == 0.56


def test_build_live_cfb_team_totals_wraps_each_matched_team_total():
    tts = build_live_cfb_team_totals([_matched_team_total(), _matched_team_total()])
    assert len(tts) == 2
    assert all(isinstance(t, LiveCfbTeamTotal) for t in tts)


def _matched_overtime():
    def side(venue, s):
        return SpreadSide(side=s, ref=f"{venue}-{s}", bid=None, ask=None, price_source="t")
    def no(venue):
        return NormalizedOvertime(venue=venue, sport="cfb", game_date=date(2026, 9, 12),
                                  away="wake forest", home="purdue", line=0.5,
                                  event_ref=venue,
                                  sides={"yes": side(venue, "yes"), "no": side(venue, "no")},
                                  match_key="k", game_key="cfbot|k")
    return MatchedOvertime(match_key="k", game_date=date(2026, 9, 12),
                           away="wake forest", home="purdue", line=0.5,
                           kalshi=no("kalshi"), polymarket=no("polymarket_us"), flags=[])


def test_cfb_overtime_update_kalshi_sets_both_sides():
    ot = LiveCfbOvertime(_matched_overtime())
    book = KalshiBook(ot.kalshi_ticker)
    book.apply_snapshot({"market_ticker": ot.kalshi_ticker,
                         "yes": [[12, 10]], "no": [[90, 5]]}, seq=1)
    ot.update_kalshi(ot.kalshi_ticker, book)
    assert ot.matched.kalshi.sides["yes"].ask == 0.1
    assert ot.matched.kalshi.sides["no"].ask == 0.88


def test_build_live_cfb_overtimes_wraps_each_matched_overtime():
    ots = build_live_cfb_overtimes([_matched_overtime(), _matched_overtime()])
    assert len(ots) == 2
    assert all(isinstance(o, LiveCfbOvertime) for o in ots)


# --- 2026-10-09: CFB moneyline is the second family allowed to place real
# orders. The allow-list is the safety boundary - pin it exactly. ---

def test_execution_allow_list_and_each_familys_fee_formula():
    """Pinned exactly (2026-10-10 expansion): every family except tennis
    match winner (retirement-settlement mismatch, monitor-only), each with
    ITS sport's fee formula - a wrong fee formula would mis-price the
    pre-trade edge check."""
    from bot import live_detector as ld, arb_scanner as a
    mlb = {ld.LiveGame, ld.LiveTotal, ld.LiveSpread, ld.LiveF5Winner,
           ld.LiveF5Total, ld.LiveF5Spread}
    cfb = {ld.LiveCfbGame, ld.LiveCfbTotal, ld.LiveCfbSpread,
           ld.LiveCfbTeamTotal, ld.LiveCfbOvertime}
    nfl = {ld.LiveNflGame, ld.LiveNflTotal, ld.LiveNflSpread, ld.LiveNflTeamTotal,
           ld.LiveNflOvertime, ld.LiveNflFirstHalfWinner, ld.LiveNflFirstHalfSpread,
           ld.LiveNflFirstHalfTotal, ld.LiveNflFirstHalfTeamTotal,
           ld.LivePeriodWinner, ld.LivePeriodSpread, ld.LivePeriodTotal}
    tennis = {ld.LiveTennisTotal, ld.LiveTennisSpread, ld.LiveTennisSetWinner}
    expected = {**{c: a.compute_mlb_fees for c in mlb}, **{c: a.compute_cfb_fees for c in cfb},
                **{c: a.compute_nfl_fees for c in nfl}, **{c: a.compute_tennis_fees for c in tennis}}
    assert ld._EXECUTION_FEE_FN == expected
    assert ld.LiveTennisMatch not in ld._EXECUTION_FEE_FN


def test_non_allow_listed_family_is_refused_even_with_a_risk_manager(monkeypatch):
    from bot import live_detector as ld
    called = []
    monkeypatch.setattr(ld.executor, "execute_matched_opportunity",
                        lambda *a, **k: called.append(1))
    fake = type("LiveCfbSpreadLike", (), {})()
    fake.matched = type("M", (), {"game_key": "x"})()
    ld._attempt_real_execution(fake, {}, risk_manager=object())
    assert called == []


def test_cfb_game_execution_uses_cfb_fees_and_the_relaxed_gate(monkeypatch):
    from bot import live_detector as ld, arb_scanner
    seen = {}
    monkeypatch.setattr(ld.executor, "execute_matched_opportunity",
                        lambda matched, combo, rm, **k: seen.update(k))
    live = ld.LiveCfbGame.__new__(ld.LiveCfbGame)
    live.matched = type("M", (), {"game_key": "cfb|x"})()
    ld._attempt_real_execution(live, {}, risk_manager=object())
    assert seen["fee_fn"] is arb_scanner.compute_cfb_fees
    from bot import config
    assert seen["allow_disagreement"] is config.ALLOW_DISAGREEMENT_TRADES
    assert seen["source"] == "live_detector"


def test_cfb_game_recompute_forwards_the_risk_manager(monkeypatch):
    from bot import live_detector as ld
    seen = {}
    monkeypatch.setattr(ld, "_recompute_window",
                        lambda live, combo, out, th, now, md=None, rm=None: seen.update(rm=rm))
    rm = object()
    g = LiveCfbGame(_matched_game())
    g.recompute(io.StringIO() if "io" in globals() else None, 0.03, 0.0, {}, rm)
    assert seen["rm"] is rm


def test_live_quotes_read_the_websocket_fed_sides_at_call_time(monkeypatch):
    from bot import live_detector as ld
    seen = {}
    monkeypatch.setattr(ld.executor, "execute_matched_opportunity",
                        lambda matched, combo, rm, **k: seen.update(k))
    g = LiveCfbGame(_matched_game())
    away, home = g.matched.away, g.matched.home
    combo = {"leg_1": f"kalshi:{away}", "leg_2": f"polymarket_us:{home}"}
    ld._attempt_real_execution(g, combo, risk_manager=object())
    # values change AFTER the call is set up - the closure must read them live
    g.matched.kalshi.sides[away].ask, g.matched.kalshi.sides[away].ask_size = 0.31, 12
    g.matched.polymarket.sides[home].ask, g.matched.polymarket.sides[home].ask_size = 0.62, 40
    assert seen["live_quotes"]() == {"kalshi_ask": 0.31, "kalshi_size": 12,
                                     "poly_ask": 0.62, "poly_size": 40}
