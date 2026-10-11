"""
Tennis live-detector wiring tests — added 2026-09-14 the SAME cycle
tennis itself was built (not deferred, see live_detector.py's own module
note on why). Same scope discipline as every other sport's wiring test
file: the shared window state machine is already covered exhaustively by
test_live_detector.py's MLB tests and isn't re-derived here - these
target only what's actually NEW: did each LiveTennis* class wire its own
update_kalshi/update_polymarket correctly, including the spread family's
subject_is_long decode in both orientations.
"""

import io
import json
from datetime import date

from bot.tennis_ingest import (NormalizedMatch, NormalizedSetWinner, NormalizedSpread,
                               NormalizedTotal, Side)
from bot.tennis_matcher import MatchedMatch, MatchedSetWinner, MatchedSpread, MatchedTotal
from bot.kalshi_orderbook import OrderBook as KalshiBook
from bot.live_detector import (
    LiveTennisMatch, LiveTennisSetWinner, LiveTennisSpread, LiveTennisTotal,
    build_live_tennis_matches, build_live_tennis_set_winners,
    build_live_tennis_spreads, build_live_tennis_totals,
)
from bot.polymarket_orderbook import OrderBook as PMBook


def _side(venue, s, price_source="t"):
    return Side(side=s, ref=f"{venue}-{s}", bid=None, ask=None, price_source=price_source)


def _player_sides(venue, long_player):
    """Polymarket sides carry their real ingest-time long/short label -
    the live update must route by THAT, not by alphabetical player_a/b."""
    def ps(name, letter):
        if venue != "polymarket_us":
            return _side(venue, letter)
        return _side(venue, letter, "pmus_long_quote" if name == long_player
                     else "pmus_short_quote")
    return {"alexander zverev": ps("alexander zverev", "a"),
            "ben shelton": ps("ben shelton", "b")}


def _matched_match(long_player="alexander zverev"):
    def nm(venue):
        return NormalizedMatch(venue=venue, sport="tennis", tour="atp",
                               match_date=date(2026, 9, 14), player_a="alexander zverev",
                               player_b="ben shelton", event_ref=venue,
                               sides=_player_sides(venue, long_player),
                               match_key="k", game_key="tennisatpmatch|k")
    return MatchedMatch(tour="atp", match_key="k", match_date=date(2026, 9, 14),
                        player_a="alexander zverev", player_b="ben shelton",
                        kalshi=nm("kalshi"), polymarket=nm("polymarket_us"), flags=[])


def test_match_init_discards_ingest_time_kalshi_ask_size():
    matched = _matched_match()
    matched.kalshi.sides["alexander zverev"].ask_size = 99999.5
    m = LiveTennisMatch(matched)
    assert m.matched.kalshi.sides["alexander zverev"].ask_size is None


def test_match_update_kalshi_sets_the_right_side():
    m = LiveTennisMatch(_matched_match())
    book = KalshiBook(m.kalshi_away_ticker)
    book.apply_snapshot({"market_ticker": m.kalshi_away_ticker,
                         "yes": [[40, 100]], "no": [[58, 30]]}, seq=1)
    m.update_kalshi(m.kalshi_away_ticker, book)
    assert m.matched.kalshi.sides["alexander zverev"].ask == 0.42
    assert m.matched.kalshi.sides["ben shelton"].ask is None


def test_match_update_polymarket_sets_both_sides():
    m = LiveTennisMatch(_matched_match())
    book = PMBook(m.pm_slug)
    book.apply({"marketSlug": m.pm_slug,
               "bids": [{"px": {"value": "0.4300"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.4500"}, "qty": "20.0"}]})
    m.update_polymarket(book)
    assert m.matched.polymarket.sides["alexander zverev"].ask == 0.45
    assert m.matched.polymarket.sides["ben shelton"].ask == 0.57


def test_match_recompute_opens_and_closes_a_window():
    m = LiveTennisMatch(_matched_match())
    m.matched.kalshi.sides["alexander zverev"].ask = 0.30
    m.matched.kalshi.sides["ben shelton"].ask = 0.65
    m.matched.polymarket.sides["alexander zverev"].ask = 0.65
    m.matched.polymarket.sides["ben shelton"].ask = 0.30
    out = io.StringIO()
    m.recompute(out, threshold=0.03, now=100.0)
    assert m.window_open_since == 100.0

    m.matched.polymarket.sides["ben shelton"].ask = 0.65
    m.recompute(out, threshold=0.03, now=120.0)
    assert m.window_open_since is None
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l["kind"] for l in lines] == ["open", "close"]


def test_build_live_tennis_matches_wraps_each_matched():
    ms = build_live_tennis_matches([_matched_match(), _matched_match()])
    assert len(ms) == 2
    assert all(isinstance(m, LiveTennisMatch) for m in ms)


def _matched_total():
    def nt(venue):
        return NormalizedTotal(venue=venue, sport="tennis", tour="atp", unit="games",
                               match_date=date(2026, 9, 14), player_a="a", player_b="b",
                               line=47.5, event_ref=venue,
                               sides={"over": _side(venue, "over"), "under": _side(venue, "under")},
                               match_key="k", game_key="k")
    return MatchedTotal(tour="atp", unit="games", match_key="k", match_date=date(2026, 9, 14),
                        player_a="a", player_b="b", line=47.5,
                        kalshi=nt("kalshi"), polymarket=nt("polymarket_us"), flags=[])


def test_total_update_kalshi_sets_both_sides_from_one_book():
    t = LiveTennisTotal(_matched_total())
    book = KalshiBook(t.kalshi_ticker)
    book.apply_snapshot({"market_ticker": t.kalshi_ticker,
                         "yes": [[48, 10]], "no": [[53, 5]]}, seq=1)
    t.update_kalshi(t.kalshi_ticker, book)
    assert t.matched.kalshi.sides["over"].ask == 0.47
    assert t.matched.kalshi.sides["under"].ask == 0.52


def test_build_live_tennis_totals_wraps_each_matched():
    ts = build_live_tennis_totals([_matched_total(), _matched_total()])
    assert len(ts) == 2
    assert all(isinstance(t, LiveTennisTotal) for t in ts)


def _matched_spread(subject_is_long):
    def ns(venue):
        kwargs = {"subject_is_long": subject_is_long} if venue == "polymarket_us" else {}
        return NormalizedSpread(venue=venue, sport="tennis", tour="atp", unit="games",
                                match_date=date(2026, 9, 14), player_a="a", player_b="b",
                                player="a", line=4.5, event_ref=venue,
                                sides={"cover": _side(venue, "cover"),
                                      "no_cover": _side(venue, "no_cover")},
                                match_key="k", game_key="k", **kwargs)
    return MatchedSpread(tour="atp", unit="games", match_key="k", match_date=date(2026, 9, 14),
                         player_a="a", player_b="b", player="a", line=4.5,
                         kalshi=ns("kalshi"), polymarket=ns("polymarket_us"), flags=[])


def test_spread_update_polymarket_when_subject_is_the_long_side():
    s = LiveTennisSpread(_matched_spread(subject_is_long=True))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.6000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.6200"}, "qty": "5.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["cover"].ask == 0.62
    assert s.matched.polymarket.sides["no_cover"].ask == 0.4


def test_spread_update_polymarket_when_subject_is_the_short_side():
    s = LiveTennisSpread(_matched_spread(subject_is_long=False))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.6000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.6200"}, "qty": "5.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["no_cover"].ask == 0.62
    assert s.matched.polymarket.sides["cover"].ask == 0.4


def test_build_live_tennis_spreads_wraps_each_matched():
    ss = build_live_tennis_spreads([_matched_spread(True), _matched_spread(False)])
    assert len(ss) == 2
    assert all(isinstance(s, LiveTennisSpread) for s in ss)


def _matched_set_winner(long_player="alexander zverev"):
    def nsw(venue):
        return NormalizedSetWinner(venue=venue, sport="tennis", tour="atp", set_number=2,
                                   match_date=date(2026, 9, 14), player_a="alexander zverev",
                                   player_b="ben shelton", event_ref=venue,
                                   sides=_player_sides(venue, long_player),
                                   match_key="k", game_key="k")
    return MatchedSetWinner(tour="atp", set_number=2, match_key="k", match_date=date(2026, 9, 14),
                            player_a="alexander zverev", player_b="ben shelton",
                            kalshi=nsw("kalshi"), polymarket=nsw("polymarket_us"), flags=[])


def test_set_winner_update_kalshi_sets_the_right_side():
    sw = LiveTennisSetWinner(_matched_set_winner())
    book = KalshiBook(sw.kalshi_away_ticker)
    book.apply_snapshot({"market_ticker": sw.kalshi_away_ticker,
                         "yes": [[55, 10]], "no": [[47, 5]]}, seq=1)
    sw.update_kalshi(sw.kalshi_away_ticker, book)
    assert sw.matched.kalshi.sides["alexander zverev"].ask == 0.53
    assert sw.matched.kalshi.sides["ben shelton"].ask is None


def test_set_winner_update_polymarket_sets_both_sides():
    sw = LiveTennisSetWinner(_matched_set_winner())
    book = PMBook(sw.pm_slug)
    book.apply({"marketSlug": sw.pm_slug,
               "bids": [{"px": {"value": "0.5000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.5300"}, "qty": "5.0"}]})
    sw.update_polymarket(book)
    assert sw.matched.polymarket.sides["alexander zverev"].ask == 0.53
    assert sw.matched.polymarket.sides["ben shelton"].ask == 0.5


def test_build_live_tennis_set_winners_wraps_each_matched():
    sws = build_live_tennis_set_winners([_matched_set_winner(), _matched_set_winner()])
    assert len(sws) == 2
    assert all(isinstance(sw, LiveTennisSetWinner) for sw in sws)


# --- 2026-10-09 regression: Polymarket's long side is NOT always player_a.
# player_a/player_b are alphabetical; the live update used to assign
# long -> player_a, swapping both players' prices whenever the
# alphabetically-first player was on the short side (seen live on ATP
# Fery vs Khachanov - a fake, exactly-mirrored 47c DISAGREEMENT).


def test_match_update_polymarket_when_long_side_is_player_b():
    m = LiveTennisMatch(_matched_match(long_player="ben shelton"))
    book = PMBook(m.pm_slug)
    book.apply({"marketSlug": m.pm_slug,
               "bids": [{"px": {"value": "0.4300"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.4500"}, "qty": "20.0"}]})
    m.update_polymarket(book)
    assert m.matched.polymarket.sides["ben shelton"].ask == 0.45       # long
    assert m.matched.polymarket.sides["alexander zverev"].ask == 0.57  # short


def test_set_winner_update_polymarket_when_long_side_is_player_b():
    sw = LiveTennisSetWinner(_matched_set_winner(long_player="ben shelton"))
    book = PMBook(sw.pm_slug)
    book.apply({"marketSlug": sw.pm_slug,
               "bids": [{"px": {"value": "0.5000"}, "qty": "10.0"}],
               "offers": [{"px": {"value": "0.5300"}, "qty": "5.0"}]})
    sw.update_polymarket(book)
    assert sw.matched.polymarket.sides["ben shelton"].ask == 0.53
    assert sw.matched.polymarket.sides["alexander zverev"].ask == 0.5
