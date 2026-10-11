"""
Live detector state machine: feeding live WebSocket book updates into a
MatchedGame's existing .ask fields, and the window open/peak/close logic.
Reuses arb_scanner.best_combo (the same math bot/main.py uses) rather than
a parallel implementation, so these tests focus on the wiring around it.
"""

import asyncio
import io
import json

import pytest
from datetime import date

from bot import arb_scanner, config
from bot.kalshi_orderbook import OrderBook as KalshiBook
from bot.live_detector import (
    LiveF5Spread, LiveF5Total, LiveF5Winner, LiveGame, LiveSpread, LiveTotal,
    build_live_f5_spreads, build_live_f5_totals, build_live_f5_winners,
    build_live_games, build_live_spreads, build_live_totals,
    _trade_freshness_notes, _depth_notes, _pm_ask_ladder, _kalshi_ask_ladder,
    _same_venue_market_notes, simulate_same_venue_execution,
    simulate_cross_venue_execution,
)
from bot.mlb_ingest import (
    GameSide, NormalizedF5Spread, NormalizedF5Total, NormalizedF5Winner,
    NormalizedGame, NormalizedSpread, NormalizedTotal, SpreadSide, TIE,
    TotalSide,
)
from bot.mlb_matcher import (
    MatchedF5Spread, MatchedF5Total, MatchedF5Winner, MatchedGame,
    MatchedSpread, MatchedTotal,
)
from bot.polymarket_orderbook import OrderBook as PMBook


def _matched(*, flags=()):
    def ng(venue):
        sides = {
            "SD": GameSide("SD", f"KXMLBGAME-26SEP111234SDSF-SD"
                          if venue == "kalshi" else "aec-mlb-sd-sf-2026-09-11",
                          None, None, "t"),
            "SF": GameSide("SF", f"KXMLBGAME-26SEP111234SDSF-SF"
                          if venue == "kalshi" else "aec-mlb-sd-sf-2026-09-11",
                          None, None, "t"),
        }
        return NormalizedGame(venue=venue, sport="mlb", game_date=date(2026, 9, 11),
                              away="SD", home="SF", event_ref=venue, sides=sides,
                              match_key="mlb|2026-09-11|SD-SF",
                              game_key="mlb|2026-09-11|SD@SF")
    return MatchedGame(match_key="mlb|2026-09-11|SD-SF",
                       game_date=date(2026, 9, 11), away="SD", home="SF",
                       kalshi=ng("kalshi"), polymarket=ng("polymarket_us"),
                       flags=list(flags))


def test_init_discards_the_ingest_time_kalshi_ask_size():
    """Real bug found live 2026-09-12/13: mlb_ingest.py seeds a Kalshi
    side's `.ask_size` from the REST `yes_ask_size_fp` field (the same
    field bot/report.py already warns is untrustworthy for MLB) at
    startup. Before update_kalshi() ever touches a side, LiveGame must
    not report that inherited number as if it were a live WS size - a
    handful of real "clean" windows that night carried Kalshi sizes in
    the tens of thousands (one over 74,000) because of exactly this."""
    matched = _matched()
    matched.kalshi.sides["SD"].ask_size = 142549.87  # simulates the bad REST value
    g = LiveGame(matched)
    assert g.matched.kalshi.sides["SD"].ask_size is None
    assert g.matched.kalshi.sides["SF"].ask_size is None


def test_update_kalshi_sets_the_right_side_from_the_ticker():
    g = LiveGame(_matched())
    book = KalshiBook(g.kalshi_away_ticker)
    book.apply_snapshot({"market_ticker": g.kalshi_away_ticker,
                         "yes": [[40, 100]], "no": [[58, 30]]}, seq=1)
    g.update_kalshi(g.kalshi_away_ticker, book)
    assert g.matched.kalshi.sides["SD"].ask == 0.42  # 100 - 58
    assert g.matched.kalshi.sides["SD"].ask_size == 30
    assert g.matched.kalshi.sides["SF"].ask is None  # untouched


def test_update_kalshi_home_leg_updates_the_other_side():
    g = LiveGame(_matched())
    book = KalshiBook(g.kalshi_home_ticker)
    book.apply_snapshot({"market_ticker": g.kalshi_home_ticker,
                         "yes": [[55, 50]], "no": [[47, 10]]}, seq=1)
    g.update_kalshi(g.kalshi_home_ticker, book)
    assert g.matched.kalshi.sides["SF"].ask == 0.53  # 100 - 47


def test_update_polymarket_sets_both_sides_from_one_book():
    g = LiveGame(_matched())
    book = PMBook(g.pm_slug)
    book.apply({"marketSlug": g.pm_slug,
               "bids": [{"px": {"value": "0.4600"}, "qty": "100.0"}],
               "offers": [{"px": {"value": "0.4650"}, "qty": "50.0"}]})
    g.update_polymarket(book)
    assert g.matched.polymarket.sides["SD"].ask == 0.465   # away = long_ask
    assert g.matched.polymarket.sides["SF"].ask == 0.54    # home = 1 - long_bid


def test_update_missing_book_side_leaves_ask_none():
    g = LiveGame(_matched())
    book = PMBook(g.pm_slug)
    book.apply({"marketSlug": g.pm_slug, "offers": []})  # empty book
    g.update_polymarket(book)
    assert g.matched.polymarket.sides["SD"].ask is None


# --- recompute: window open / peak / close --------------------------------

def _set_asks(matched, *, k_away=None, k_home=None, p_away=None, p_home=None):
    if k_away is not None:
        matched.kalshi.sides[matched.away].ask = k_away
    if k_home is not None:
        matched.kalshi.sides[matched.home].ask = k_home
    if p_away is not None:
        matched.polymarket.sides[matched.away].ask = p_away
    if p_home is not None:
        matched.polymarket.sides[matched.home].ask = p_home


def test_recompute_opens_a_window_and_writes_one_event():
    g = LiveGame(_matched())
    # kalshi SD 0.40 + pm SF 0.40 = 0.80 cost -> big positive edge
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)

    assert g.window_open_since == 100.0
    assert g.window_peak > 0.03
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert len(lines) == 1 and lines[0]["kind"] == "open"


def test_logged_event_includes_the_exact_leg_refs():
    """Real gap found 2026-09-14 building bot/paper_trade.py: logged events
    never carried leg_1_ref/leg_2_ref at all, so nothing could re-fetch the
    EXACT ticker/slug a window was about after the fact - only the
    human-readable direction string. Any tool that wants to recheck a
    logged opportunity needs these."""
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    rec = json.loads(out.getvalue())
    assert rec["leg_1_ref"] == g.kalshi_away_ticker
    assert rec["leg_2_ref"] == g.pm_slug


def test_recompute_does_not_reopen_while_already_open_but_tracks_peak():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    first_peak = g.window_peak

    # edge improves further - should update peak, not write a new "open"
    _set_asks(g.matched, p_home=0.30)  # cheaper -> bigger edge
    g.recompute(out, threshold=0.03, now=101.0)

    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert len(lines) == 1  # still just the one "open" event
    assert g.window_peak > first_peak
    assert g.window_open_since == 100.0  # unchanged


def test_recompute_closes_the_window_and_records_duration():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)

    _set_asks(g.matched, p_home=0.90)  # edge collapses
    g.recompute(out, threshold=0.03, now=135.0)

    assert g.window_open_since is None
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert len(lines) == 2
    assert lines[1]["kind"] == "close"
    assert lines[1]["duration_s"] == 35.0


def test_recompute_closes_and_reopens_when_direction_changes_above_threshold():
    """Real bug found live 2026-09-12/13: without this, a game where SOME
    combo keeps clearing the threshold for hours - even as the specific
    mispricing driving it changes completely as the game evolves - reads
    as one giant window that never closes, silently swallowing whatever
    happened in between. See _recompute_window()'s docstring for the
    concrete CIN@MIL example this test is modeled on."""
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    assert g.window_direction == "kalshi:SD+pmus:SF"

    # the opportunity flips entirely to the other direction - still well
    # above threshold the whole time, so the old code never closed at all
    _set_asks(g.matched, k_away=0.90, k_home=0.40, p_away=0.40, p_home=0.90)
    g.recompute(out, threshold=0.03, now=250.0)

    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l["kind"] for l in lines] == ["open", "close", "open"]
    assert lines[1]["direction"] == "kalshi:SD+pmus:SF"
    assert lines[1]["duration_s"] == 150.0
    assert lines[2]["direction"] == "kalshi:SF+pmus:SD"
    assert g.window_open_since == 250.0  # the new window just opened
    assert g.window_direction == "kalshi:SF+pmus:SD"


def test_recompute_closes_an_open_window_if_the_combo_disappears():
    """A missing price on either leg (arb_scanner.best_combo returning
    None) must close an open window rather than leave it stuck forever -
    the same principle as the direction-change fix above."""
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    assert g.window_open_since is not None

    g.matched.polymarket.sides[g.matched.away].ask = None
    g.matched.polymarket.sides[g.matched.home].ask = None
    g.recompute(out, threshold=0.03, now=140.0)

    assert g.window_open_since is None
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l["kind"] for l in lines] == ["open", "close"]


def test_recompute_with_no_priced_combo_does_nothing():
    g = LiveGame(_matched())  # no asks set at all
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    assert g.window_open_since is None
    assert out.getvalue() == ""


def test_recompute_below_threshold_never_opens_a_window():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.50, k_home=0.52, p_away=0.51, p_home=0.50)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    assert g.window_open_since is None
    assert out.getvalue() == ""


def test_recompute_derives_flags_from_live_prices_not_the_match_time_snapshot():
    # The real bug, caught live 2026-09-11/12: a game that matched CLEAN
    # (no flags - agreeable prices at the moment the stream connected) can
    # develop a huge cross-venue price gap hours into a live game. If
    # recompute() trusted the flags list frozen at match time, that gap
    # would NEVER get flagged, no matter how large or how long it ran -
    # which is exactly what happened to a real F5 winner market that
    # night. recompute() must re-derive flags from the CURRENT live asks
    # every time, via mlb_matcher.game_flags().
    g = LiveGame(_matched(flags=[]))  # clean at match time
    assert g.matched.flags == []

    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)

    assert g.matched.flags != []
    assert any("DISAGREEMENT" in f for f in g.matched.flags)
    rec = json.loads(out.getvalue())
    assert any("DISAGREEMENT" in f for f in rec["flags"])


def test_flagged_game_still_detects_and_logs_flags():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    rec = json.loads(out.getvalue())
    assert any("DISAGREEMENT" in f for f in rec["flags"])


# --- trade freshness + price proximity, added 2026-09-14 -------------------
# Real finding: a tennis leg with a tight, plausible-looking spread and real
# size had its last ACTUAL trade 11 hours before the window was observed -
# a "big edge" that was really one live quote drifting toward a dead one,
# not a stable, capturable gap. _trade_freshness_notes checks each leg's
# real last-trade time AND last-trade PRICE (combo["leg_1_ref"]/["leg_2_ref"]
# are always the exact Kalshi ticker / Polymarket slug used for that leg)
# against config.TRADE_FRESHNESS_SECONDS / TRADE_PRICE_PROXIMITY_CENTS.
# {ref: (last_trade_ts, last_trade_price)} is the real shape run() keeps.

_SD_KALSHI_TICKER = "KXMLBGAME-26SEP111234SDSF-SD"
_SF_KALSHI_TICKER = "KXMLBGAME-26SEP111234SDSF-SF"
_PM_SLUG = "aec-mlb-sd-sf-2026-09-11"


def _sd_kalshi_pmus_sf_combo():
    return {"leg_1": "kalshi:SD", "leg_1_ref": _SD_KALSHI_TICKER,
           "leg_1_price": 0.40,
           "leg_2": "polymarket_us:SF", "leg_2_ref": _PM_SLUG,
           "leg_2_price": 0.40,
           "direction": "kalshi:SD+pmus:SF", "net_edge": 0.05}


def test_trade_freshness_notes_empty_when_both_dicts_are_none():
    """Default/backward-compat path: a caller that hasn't wired trade
    tracking up (every existing test above, and any future one) must see
    NO staleness notes at all, not a false "stale" flag on everything."""
    assert _trade_freshness_notes(_sd_kalshi_pmus_sf_combo(), None, None, 100.0) == []


def test_trade_freshness_notes_flags_a_kalshi_leg_with_no_recorded_trade():
    combo = _sd_kalshi_pmus_sf_combo()
    notes = _trade_freshness_notes(combo, {}, {_PM_SLUG: (99.0, 0.40)}, 100.0)
    assert len(notes) == 1
    assert "STALE QUOTE" in notes[0] and "kalshi:SD" in notes[0]


def test_trade_freshness_notes_flags_a_kalshi_leg_with_an_old_trade():
    combo = _sd_kalshi_pmus_sf_combo()
    old_ts = 100.0 - config.TRADE_FRESHNESS_SECONDS - 1
    notes = _trade_freshness_notes(
        combo, {_SD_KALSHI_TICKER: (old_ts, 0.40)}, {_PM_SLUG: (99.0, 0.40)}, 100.0)
    assert len(notes) == 1 and "kalshi:SD" in notes[0]


def test_trade_freshness_notes_flags_a_stale_polymarket_leg():
    combo = _sd_kalshi_pmus_sf_combo()
    notes = _trade_freshness_notes(
        combo, {_SD_KALSHI_TICKER: (99.0, 0.40)}, {}, 100.0)
    assert len(notes) == 1
    assert "STALE QUOTE" in notes[0] and "polymarket_us:SF" in notes[0]


def test_trade_freshness_notes_empty_when_both_legs_recently_traded_at_the_quoted_price():
    combo = _sd_kalshi_pmus_sf_combo()
    recent = 100.0 - config.TRADE_FRESHNESS_SECONDS + 1
    notes = _trade_freshness_notes(
        combo, {_SD_KALSHI_TICKER: (recent, 0.40)},
        {_PM_SLUG: (recent, 0.40)}, 100.0)
    assert notes == []


def test_trade_freshness_notes_flags_both_legs_when_both_are_stale():
    combo = _sd_kalshi_pmus_sf_combo()
    notes = _trade_freshness_notes(combo, {}, {}, 100.0)
    assert len(notes) == 2


# --- price proximity specifically (distinct from recency) ------------------

def test_trade_freshness_notes_flags_a_recent_kalshi_trade_far_from_the_ask():
    """The follow-up finding, same day: recency alone isn't enough - a
    trade CAN be recent and still say nothing about the current ask if it
    happened at a very different price. leg_1_price is 0.40; a trade 1s
    ago at 0.10 is recent but 30c away."""
    combo = _sd_kalshi_pmus_sf_combo()
    notes = _trade_freshness_notes(
        combo, {_SD_KALSHI_TICKER: (99.0, 0.10)}, {_PM_SLUG: (99.0, 0.40)}, 100.0)
    assert len(notes) == 1
    assert "STALE PRICE" in notes[0] and "kalshi:SD" in notes[0]


def test_trade_freshness_notes_tolerates_a_small_price_drift():
    combo = _sd_kalshi_pmus_sf_combo()  # leg_1_price 0.40
    notes = _trade_freshness_notes(
        combo, {_SD_KALSHI_TICKER: (99.0, 0.41)},  # 1c drift
        {_PM_SLUG: (99.0, 0.40)}, 100.0)
    assert notes == []


def test_trade_freshness_notes_checks_polymarket_price_against_both_orientations():
    """Polymarket's last_trade_price is on the LONG token specifically; a
    trade on the SHORT side at 0.40 shows up as a long-side trade at 0.60
    (1 - 0.40) - this must still read as "at the quoted price", not stale,
    since it's the identical real transaction. leg_2_price is 0.40."""
    combo = _sd_kalshi_pmus_sf_combo()
    notes = _trade_freshness_notes(
        combo, {_SD_KALSHI_TICKER: (99.0, 0.40)},
        {_PM_SLUG: (99.0, 0.60)}, 100.0)  # complement of 0.40
    assert notes == []


def test_trade_freshness_notes_flags_a_polymarket_price_far_in_both_orientations():
    combo = _sd_kalshi_pmus_sf_combo()  # leg_2_price 0.40
    notes = _trade_freshness_notes(
        combo, {_SD_KALSHI_TICKER: (99.0, 0.40)},
        {_PM_SLUG: (99.0, 0.90)}, 100.0)  # neither 0.90 nor 0.10 is near 0.40
    assert len(notes) == 1
    assert "STALE PRICE" in notes[0] and "polymarket_us:SF" in notes[0]


def test_trade_freshness_notes_can_emit_both_recency_and_price_notes_for_one_leg():
    """An old, far-off trade fails BOTH checks - both notes should surface,
    not just the first one found."""
    combo = _sd_kalshi_pmus_sf_combo()
    old_ts = 100.0 - config.TRADE_FRESHNESS_SECONDS - 1
    notes = _trade_freshness_notes(
        combo, {_SD_KALSHI_TICKER: (old_ts, 0.05)}, {_PM_SLUG: (99.0, 0.40)}, 100.0)
    assert len(notes) == 2
    assert any("STALE QUOTE" in n for n in notes)
    assert any("STALE PRICE" in n for n in notes)


def test_recompute_merges_stale_quote_notes_into_matched_flags_when_provided():
    """End-to-end through LiveGame.recompute(), not just the helper -
    confirms the new optional `market_data` param actually reaches
    _recompute_window and lands in the logged event's flags."""
    g = LiveGame(_matched(flags=[]))
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    market_data = {"kalshi_last_trade": {},
                   "pm_last_trade": {g.pm_slug: (100.0, 0.40)}}
    g.recompute(out, threshold=0.03, now=100.0, market_data=market_data)
    assert any("STALE QUOTE" in f for f in g.matched.flags)
    rec = json.loads(out.getvalue())
    assert any("STALE QUOTE" in f for f in rec["flags"])


def test_recompute_omits_stale_quote_notes_when_trade_dicts_are_not_passed():
    """The overwhelming majority of existing callers (every test above,
    plus anything not yet wired to trade tracking) must see identical
    behavior to before this feature existed."""
    g = LiveGame(_matched(flags=[]))
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    assert not any("STALE QUOTE" in f for f in g.matched.flags)


# --- depth / sweep-cost check, added 2026-09-14 -----------------------------
# Second of the three checks Michael asked for, in order. Even a fresh,
# correctly-priced quote can be a "huge edge, 1 contract" situation - the
# top-of-book price alone can't tell that apart from a real, deep book.

def test_pm_ask_ladder_picks_offers_when_the_long_side_matches():
    offers = [(0.40, 100), (0.42, 50)]
    bids = [(0.10, 100)]  # short-ask top would be 0.90 - not close to 0.40
    assert _pm_ask_ladder(offers, bids, quoted_price=0.40) == offers


def test_pm_ask_ladder_derives_the_short_side_from_bids_when_that_matches():
    offers = [(0.90, 100)]  # long-ask top 0.90 - not close to 0.40
    bids = [(0.60, 100), (0.55, 50)]  # short-ask top = 1-0.60 = 0.40
    assert _pm_ask_ladder(offers, bids, quoted_price=0.40) == [(0.40, 100), (0.45, 50)]


def test_pm_ask_ladder_empty_when_both_sides_are_empty():
    assert _pm_ask_ladder([], [], quoted_price=0.40) == []


def test_depth_notes_empty_when_both_dicts_are_none():
    combo = _sd_kalshi_pmus_sf_combo()
    assert _depth_notes(combo, None, None) == []


def test_depth_notes_flags_a_kalshi_leg_that_cannot_fill_the_target_size():
    combo = _sd_kalshi_pmus_sf_combo()  # leg_1_price 0.40
    thin_ladder = [(0.40, 2)]  # only 2 contracts, target is much larger
    notes = _depth_notes(combo, {_SD_KALSHI_TICKER: (thin_ladder, [])}, None)
    assert len(notes) == 1
    assert "THIN BOOK" in notes[0] and "kalshi:SD" in notes[0]


def test_depth_notes_flags_a_kalshi_leg_where_filling_target_size_costs_too_much():
    combo = _sd_kalshi_pmus_sf_combo()  # leg_1_price 0.40, target 10 by default
    # 2 @ 0.40 then 8 @ 0.50 -> weighted avg 0.48, 8c worse than the 0.40
    # top-of-book price (default slippage tolerance is 3c)
    ladder = [(0.40, 2), (0.50, 20)]
    notes = _depth_notes(combo, {_SD_KALSHI_TICKER: (ladder, [])}, None)
    assert len(notes) == 1
    assert "THIN BOOK" in notes[0] and "kalshi:SD" in notes[0]


def test_depth_notes_empty_when_the_book_is_genuinely_deep():
    combo = _sd_kalshi_pmus_sf_combo()
    deep_ladder = [(0.40, 100)]
    notes = _depth_notes(combo, {_SD_KALSHI_TICKER: (deep_ladder, [])},
                         {_PM_SLUG: ([(0.60, 100)], [(0.40, 100)])})
    assert notes == []


def test_kalshi_ask_ladder_picks_the_side_matching_the_quoted_price():
    """Real bug found live 2026-09-15/16: a single Kalshi ticker can price
    TWO named legs at once (cover=yes, no_cover=no on a spread market,
    for instance), but market_data["kalshi_ladder"] is keyed only by
    ticker - before this, only the yes-side ladder was ever stored, so a
    check for the "no" leg silently swept the WRONG side's ladder. Same
    "pick whichever orientation actually matches" trick _pm_ask_ladder
    already uses for Polymarket."""
    entry = ([(0.71, 50)], [(0.32, 50)])  # (yes_ladder, no_ladder)
    assert _kalshi_ask_ladder(entry, quoted_price=0.71) == [(0.71, 50)]
    assert _kalshi_ask_ladder(entry, quoted_price=0.32) == [(0.32, 50)]


def test_kalshi_ask_ladder_handles_missing_or_one_sided_entries():
    assert _kalshi_ask_ladder(None, quoted_price=0.40) == []
    assert _kalshi_ask_ladder(([], []), quoted_price=0.40) == []
    assert _kalshi_ask_ladder(([(0.40, 10)], []), quoted_price=0.40) == [(0.40, 10)]
    assert _kalshi_ask_ladder(([], [(0.60, 10)]), quoted_price=0.60) == [(0.60, 10)]


def test_depth_notes_uses_the_no_side_ladder_for_a_no_side_leg():
    """The concrete regression this bug produced: leg_1_price 0.71 with a
    yes_ladder top of 0.32 (a different real price entirely) must NOT be
    swept against the yes ladder just because it's the only one that used
    to exist - it must pick the no_ladder, whose top (0.71) actually
    matches the quoted price."""
    combo = _sd_kalshi_pmus_sf_combo()
    combo["leg_1_price"] = 0.71
    kalshi_ladder = {_SD_KALSHI_TICKER: ([(0.32, 100)], [(0.71, 100)])}
    notes = _depth_notes(combo, kalshi_ladder, None)
    assert notes == []  # deep on the CORRECT (no) side, so no THIN BOOK flag

    # now make the correct (no) side thin - must flag, proving it's really
    # reading the no_ladder and not just accepting a mismatched yes_ladder
    kalshi_ladder = {_SD_KALSHI_TICKER: ([(0.32, 100)], [(0.71, 2)])}
    notes = _depth_notes(combo, kalshi_ladder, None)
    assert len(notes) == 1
    assert "THIN BOOK" in notes[0] and "kalshi:SD" in notes[0]


def test_depth_notes_checks_the_polymarket_leg_via_the_matching_orientation():
    """_pm_ask_ladder's own orientation-selection is proven separately
    above; this confirms _depth_notes actually wires that choice into the
    depth-sufficiency check end to end. Only the SHORT orientation
    (derived from bids, 1-0.60=0.40) matches leg_2_price (0.40) - offers
    alone shows an unrelated 0.90 market and is thin either way, so a
    THIN BOOK note naming the right leg confirms the correct ladder (not
    some arbitrary default) drove the result."""
    combo = _sd_kalshi_pmus_sf_combo()  # leg_2_price 0.40
    pm_ladder = {_PM_SLUG: ([(0.60, 2)], [(0.90, 1000)])}  # bids, offers
    notes = _depth_notes(combo, None, pm_ladder)
    assert len(notes) == 1
    assert "THIN BOOK" in notes[0] and "polymarket_us:SF" in notes[0]


def test_recompute_merges_thin_book_notes_into_matched_flags_when_provided():
    """End-to-end through LiveGame.recompute()."""
    g = LiveGame(_matched(flags=[]))
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    market_data = {"kalshi_ladder": {g.kalshi_away_ticker: ([(0.40, 2)], [])}}
    g.recompute(out, threshold=0.03, now=100.0, market_data=market_data)
    assert any("THIN BOOK" in f for f in g.matched.flags)
    rec = json.loads(out.getvalue())
    assert any("THIN BOOK" in f for f in rec["flags"])


# --- persistence gate, added 2026-09-14 -------------------------------------
# Third of the three checks Michael asked for. UNLIKE the two above, this
# changes the window state machine itself (whether a window opens/gets
# logged at all), so config.PERSISTENCE_MIN_TICKS defaults to 1 - a no-op
# that opens immediately, matching every test above and every report this
# codebase has produced so far. These tests explicitly raise it via
# monkeypatch to exercise the real gating behavior.

def test_persistence_default_still_opens_immediately_on_one_tick():
    """Confirms the default (1) really is a no-op - already implied by
    every other recompute test in this file passing unchanged, but this
    pins it directly against config.PERSISTENCE_MIN_TICKS itself."""
    assert config.PERSISTENCE_MIN_TICKS == 1
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    assert g.window_open_since == 100.0


def test_persistence_gate_withholds_a_single_tick_when_raised(monkeypatch):
    monkeypatch.setattr(config, "PERSISTENCE_MIN_TICKS", 2)
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    assert g.window_open_since is None  # not confirmed yet
    assert g.pending_ticks == 1
    assert out.getvalue() == ""  # nothing logged - never claim a window existed


def test_persistence_gate_opens_once_confirmed_on_the_nth_tick(monkeypatch):
    monkeypatch.setattr(config, "PERSISTENCE_MIN_TICKS", 2)
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)  # tick 1 - pending
    g.recompute(out, threshold=0.03, now=101.0)  # tick 2 - confirms, same direction
    assert g.window_open_since == 101.0
    assert g.pending_ticks == 0  # cleared once promoted
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert len(lines) == 1 and lines[0]["kind"] == "open"


def test_persistence_gate_tracks_the_peak_seen_across_pending_ticks(monkeypatch):
    """The window that finally opens should reflect the BEST edge seen
    while it was building confirmation, not just whatever the confirming
    tick itself happened to show."""
    monkeypatch.setattr(config, "PERSISTENCE_MIN_TICKS", 2)
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)  # bigger edge, pending
    first_pending_peak = g.pending_peak
    _set_asks(g.matched, p_home=0.50)  # smaller edge, still well above threshold
    g.recompute(out, threshold=0.03, now=101.0)  # confirms
    assert g.window_peak == first_pending_peak  # the peak, not the smaller tick-2 edge


def test_persistence_gate_resets_the_counter_when_direction_changes_mid_pending(monkeypatch):
    monkeypatch.setattr(config, "PERSISTENCE_MIN_TICKS", 2)
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)  # pending, direction A
    assert g.pending_direction == "kalshi:SD+pmus:SF"

    _set_asks(g.matched, k_away=0.90, k_home=0.40, p_away=0.40, p_home=0.90)
    g.recompute(out, threshold=0.03, now=101.0)  # direction flips to B - restarts the count
    assert g.window_open_since is None
    assert g.pending_ticks == 1
    assert g.pending_direction == "kalshi:SF+pmus:SD"


def test_persistence_gate_discards_a_flicker_that_drops_below_threshold(monkeypatch):
    monkeypatch.setattr(config, "PERSISTENCE_MIN_TICKS", 3)
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)  # tick 1 - pending
    assert g.pending_ticks == 1

    _set_asks(g.matched, p_home=0.99)  # edge collapses below threshold
    g.recompute(out, threshold=0.03, now=101.0)
    assert g.pending_ticks == 0  # flicker discarded, never opened
    assert g.window_open_since is None
    assert out.getvalue() == ""  # no trace logged - it was never confirmed real


def test_persistence_gate_does_not_affect_an_already_open_window(monkeypatch):
    """Once a window is genuinely open (confirmed), persistence plays no
    further role - peak-tracking on an already-open window works exactly
    like the MIN_TICKS=1 tests above."""
    monkeypatch.setattr(config, "PERSISTENCE_MIN_TICKS", 2)
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    g.recompute(out, threshold=0.03, now=101.0)  # confirms and opens
    assert g.window_open_since == 101.0

    _set_asks(g.matched, p_home=0.30)  # cheaper -> bigger edge, same direction
    g.recompute(out, threshold=0.03, now=102.0)
    assert g.window_open_since == 101.0  # unchanged - still the same window
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert len(lines) == 1  # still just the one "open" - peak updated in place


# --- same-venue arb check, added 2026-09-14 ---------------------------------
# Found rechecking a real live run's flagged windows by hand, at Michael's
# request: a real Kalshi tennis match-winner market (two separately-quoted
# tickers) sat with combined ask ~0.79-0.83 for over an hour - a risk-free
# arb that needs no cross-venue settlement-correlation assumption at all.
# `_matched()`'s two Kalshi sides already have distinct refs (real tickers),
# so setting only the Kalshi asks (no Polymarket prices at all) isolates
# this from the cross-venue window entirely - best_combo() returns None
# with no PM asks, so nothing but the same-venue check can fire.

def test_recompute_opens_a_same_venue_window_when_kalshi_sides_sum_under_a_dollar():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.14, k_home=0.67)  # sums to 0.81
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    assert g.sv_open_since == 100.0
    assert g.window_open_since is None  # no PM prices - cross-venue side untouched
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert len(lines) == 1
    assert lines[0]["kind"] == "same_venue_open"
    assert lines[0]["leg_1_ref"] == g.kalshi_away_ticker
    assert lines[0]["leg_2_ref"] == g.kalshi_home_ticker
    assert lines[0]["direction"] == "kalshi:SD+kalshi:SF"


def test_recompute_does_not_open_a_same_venue_window_at_fair_prices():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.48, k_home=0.52)  # sums to $1.00 - fees make this negative
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    assert g.sv_open_since is None
    assert out.getvalue() == ""


def test_recompute_closes_the_same_venue_window_when_it_goes_away():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.14, k_home=0.67)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    assert g.sv_open_since is not None

    _set_asks(g.matched, k_home=0.90)  # sum now ~1.04 - edge gone
    g.recompute(out, threshold=0.03, now=130.0)
    assert g.sv_open_since is None
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    kinds = [l["kind"] for l in lines]
    assert kinds == ["same_venue_open", "same_venue_close"]
    assert lines[1]["duration_s"] == 30.0


def test_recompute_tracks_same_venue_peak_without_reopening():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.14, k_home=0.67)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)
    first_peak = g.sv_peak

    _set_asks(g.matched, k_home=0.60)  # even cheaper - bigger same-venue edge
    g.recompute(out, threshold=0.03, now=101.0)
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert len(lines) == 1  # still just the one open event
    assert g.sv_peak > first_peak


# --- fast execution simulation, added 2026-09-14 -----------------------
# Michael: "make it a simulation... make the execution as fast as possible
# that is realistic based on bot actually trading." Fires the instant a
# same-venue window opens; models a real bot trading directly off the
# in-memory WS price (no redundant REST recheck) with only the one
# latency a real bot can't avoid - actually getting the order to the
# exchange (config.SIMULATED_ORDER_LATENCY_MS). `sleep` is injected so
# tests don't actually wait out that latency.

async def _instant_sleep(_seconds):
    pass  # tests don't need to actually wait out the configured latency


def test_simulate_same_venue_execution_reports_would_have_filled_when_price_holds():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.14, k_home=0.67)
    combo = arb_scanner.same_venue_arb(g.matched.kalshi, config.KALSHI_FEE_COEF)
    out = io.StringIO()

    result = asyncio.run(simulate_same_venue_execution(
        g, combo, out, detected_at=100.0, sleep=_instant_sleep))

    assert result["outcome"] == "would_have_filled"
    assert result["fill_net_edge"] == combo["net_edge"]
    rec = json.loads(out.getvalue())
    assert rec["kind"] == "simulated_execution"
    assert rec["outcome"] == "would_have_filled"
    assert rec["simulated_latency_ms"] == config.SIMULATED_ORDER_LATENCY_MS


def test_simulate_same_venue_execution_reports_would_have_filled_with_deep_market_data():
    """Explicit positive case for the depth check (added after the first
    live session showed 'would_have_filled' meant 'at whatever size
    happened to be quoted', the same gap the THIN BOOK flag exists to
    catch on the detection side) - a genuinely deep book on both legs
    must still report a fill, not just skip the check via market_data=None."""
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.14, k_home=0.67)
    combo = arb_scanner.same_venue_arb(g.matched.kalshi, config.KALSHI_FEE_COEF)
    market_data = {"kalshi_ladder": {
        g.kalshi_away_ticker: ([(0.14, 100)], []),
        g.kalshi_home_ticker: ([(0.67, 100)], []),
    }}
    out = io.StringIO()

    result = asyncio.run(simulate_same_venue_execution(
        g, combo, out, detected_at=100.0, market_data=market_data, sleep=_instant_sleep))

    assert result["outcome"] == "would_have_filled"


def test_simulate_same_venue_execution_reports_would_have_filled_at_reduced_size_when_price_holds():
    """Added 2026-09-15/16: the old behavior flatly reported 'missed' the
    moment the FULL config.SWEEP_TARGET_CONTRACTS wasn't there - but if
    the smaller size that IS there is still priced well (here: only 2 of
    10 contracts, but still at the quoted 0.14/0.67, still clearing
    MIN_ARB_EDGE), a real bot would just take the smaller, real trade
    instead of walking away. realistic_net_edge - not a flat depth flag -
    now decides the outcome."""
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.14, k_home=0.67)
    combo = arb_scanner.same_venue_arb(g.matched.kalshi, config.KALSHI_FEE_COEF)
    # only 2 contracts on one leg - well under config.SWEEP_TARGET_CONTRACTS -
    # but priced exactly at the quote, so the realistic edge is unchanged
    market_data = {"kalshi_ladder": {
        g.kalshi_away_ticker: ([(0.14, 2)], []),
        g.kalshi_home_ticker: ([(0.67, 100)], []),
    }}
    out = io.StringIO()

    result = asyncio.run(simulate_same_venue_execution(
        g, combo, out, detected_at=100.0, market_data=market_data, sleep=_instant_sleep))

    assert result["outcome"] == "would_have_filled"
    assert result["fill_size"] == 2
    assert result["fill_leg_1_price"] == 0.14
    assert result["fill_leg_2_price"] == 0.67
    assert result["fill_net_edge"] == combo["net_edge"]
    assert result["depth_notes"]  # the diagnostic trail is kept either way
    rec = json.loads(out.getvalue())
    assert rec["outcome"] == "would_have_filled"


def test_simulate_same_venue_execution_reports_missed_unprofitable_at_size_when_the_realistic_price_erases_the_edge():
    """The other half of the same fix: when the realistic price at the
    size actually available is BAD (a book that looks cheap at the top
    but jumps hard past a couple contracts - the real KC@HOU pattern that
    motivated this), the outcome must still be 'missed', now with a more
    precise reason than the old blanket 'insufficient_depth' - the price
    genuinely was computed, and it wasn't good enough."""
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.14, k_home=0.67)
    combo = arb_scanner.same_venue_arb(g.matched.kalshi, config.KALSHI_FEE_COEF)
    # 2 contracts @ 0.14 then a hard jump to 0.90 for the rest - sweeping
    # to 10 costs 0.748 avg, wiping out the edge entirely
    market_data = {"kalshi_ladder": {
        g.kalshi_away_ticker: ([(0.14, 2), (0.90, 20)], []),
        g.kalshi_home_ticker: ([(0.67, 100)], []),
    }}
    out = io.StringIO()

    result = asyncio.run(simulate_same_venue_execution(
        g, combo, out, detected_at=100.0, market_data=market_data, sleep=_instant_sleep))

    assert result["outcome"] == "missed"
    assert result["reason"] == "unprofitable_at_size"
    assert "fill_net_edge" not in result  # never claim a fill the real price doesn't support
    fill = result["realistic_fill"]
    assert fill["fillable_contracts"] == 10
    assert fill["realistic_net_edge"] < 0  # a real loss at that size, not just "smaller"
    rec = json.loads(out.getvalue())
    assert rec["realistic_fill"] == fill  # also persisted to the JSONL event


def test_simulate_same_venue_execution_falls_back_to_insufficient_depth_when_realistic_fill_cannot_be_computed():
    """If one leg's ladder is missing ENTIRELY (not just thin), no real
    price can be computed at all - falls back to the older
    'insufficient_depth' reason rather than claiming a fill or fabricating
    a realistic_fill dict from incomplete data."""
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.14, k_home=0.67)
    combo = arb_scanner.same_venue_arb(g.matched.kalshi, config.KALSHI_FEE_COEF)
    # away ladder present but thin (triggers the depth flag); home ladder
    # has no entry at all, so realistic_fill can't price that leg
    market_data = {"kalshi_ladder": {
        g.kalshi_away_ticker: ([(0.14, 2)], []),
    }}
    out = io.StringIO()

    result = asyncio.run(simulate_same_venue_execution(
        g, combo, out, detected_at=100.0, market_data=market_data, sleep=_instant_sleep))

    assert result["outcome"] == "missed"
    assert result["reason"] == "insufficient_depth"
    assert "realistic_fill" not in result


def test_simulate_same_venue_execution_reports_missed_when_price_moves_during_latency():
    """The core scenario this feature exists to test: a real WS tick can
    arrive during the simulated latency window and move the price away -
    exactly what a real bot sending a real order would also face."""
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.14, k_home=0.67)
    combo = arb_scanner.same_venue_arb(g.matched.kalshi, config.KALSHI_FEE_COEF)
    # simulates a real WS tick landing WHILE the (instant, faked) latency
    # elapses - mutates the SAME live object the real update_kalshi() would
    g.matched.kalshi.sides[g.matched.away].ask = 0.60

    out = io.StringIO()
    result = asyncio.run(simulate_same_venue_execution(
        g, combo, out, detected_at=100.0, sleep=_instant_sleep))

    assert result["outcome"] == "missed"
    assert result["reason"] == "edge_gone"
    assert "fill_net_edge" not in result  # never claim a fill that wouldn't happen


def test_simulate_same_venue_execution_reports_missed_when_a_leg_disappears():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.14, k_home=0.67)
    combo = arb_scanner.same_venue_arb(g.matched.kalshi, config.KALSHI_FEE_COEF)
    g.matched.kalshi.sides[g.matched.away].ask = None

    out = io.StringIO()
    result = asyncio.run(simulate_same_venue_execution(
        g, combo, out, detected_at=100.0, sleep=_instant_sleep))

    assert result["outcome"] == "missed"
    assert result["reason"] == "no_live_ask"


def test_live_detector_module_never_imports_order_placement():
    """A direct guard, same pattern as test_paper_trade.py's - the whole
    module must never grow the ability to send a real order, not just
    this one function."""
    from bot import live_detector
    assert not hasattr(live_detector, "_place_kalshi_order")
    assert not hasattr(live_detector, "_place_polymarket_order")
    assert not hasattr(live_detector, "execute_matched_opportunity")


def test_open_same_venue_window_schedules_execution_only_inside_a_running_loop():
    """Outside a running loop (every OTHER test in this file that calls
    recompute() synchronously), scheduling must no-op rather than leak a
    Task nothing will ever drive - see _schedule_same_venue_execution."""
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.14, k_home=0.67)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)  # no running loop here
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l["kind"] for l in lines] == ["same_venue_open"]  # no simulated_execution


def test_open_same_venue_window_schedules_execution_when_a_loop_is_running():
    async def scenario():
        g = LiveGame(_matched())
        _set_asks(g.matched, k_away=0.14, k_home=0.67)
        out = io.StringIO()
        g.recompute(out, threshold=0.03, now=100.0)  # schedules the task
        await asyncio.sleep(0)  # let it start (hits its own internal sleep)
        return out

    out = asyncio.run(scenario())
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    kinds = [l["kind"] for l in lines]
    assert "same_venue_open" in kinds
    # the scheduled task's own sleep(config.SIMULATED_ORDER_LATENCY_MS) never
    # completed in this test (only a single sleep(0) yield was given), so no
    # simulated_execution should have landed yet - proves it's genuinely
    # scheduled for LATER, not run synchronously inline
    assert "simulated_execution" not in kinds


# --- cross-venue fast execution simulation, added 2026-09-14 (same day) ----
# Michael, after the same-venue version proved out well (85% simulated fill
# rate at realistic latency on real live data): "i get it so both are an
# opportunity. ok lets extend and build the next step" - his ORIGINAL idea
# was always cross-venue (Kalshi vs Polymarket), so this extends the same
# fast-execution simulation to it. Reuses _simulate_execution (the shared
# engine behind both), so most of the outcome-classification behavior is
# already covered by the same-venue tests above - these focus on what's
# actually NEW here: the _COMBO_FN lookup and the direction-changed case
# a same-venue combo structurally can't hit.

def test_combo_fn_covers_every_cross_venue_live_class():
    """A coverage guard: if a future new market family's Live* class gets
    added to run()'s dispatch but someone forgets to register it here,
    that family would silently get NO execution simulation at all - this
    fails loudly instead the moment such a class exists without an entry."""
    from bot.live_detector import _COMBO_FN
    expected = {
        LiveGame, LiveTotal, LiveSpread, LiveF5Winner, LiveF5Total, LiveF5Spread,
    }
    assert expected.issubset(_COMBO_FN.keys())
    assert len(_COMBO_FN) == 27  # pins the full count; update deliberately if it changes


def test_simulate_cross_venue_execution_reports_would_have_filled_when_price_holds():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    combo = arb_scanner.best_combo(g.matched)
    out = io.StringIO()

    result = asyncio.run(simulate_cross_venue_execution(
        g, combo, out, detected_at=100.0, sleep=_instant_sleep))

    assert result["outcome"] == "would_have_filled"
    assert result["fill_net_edge"] == combo["net_edge"]
    rec = json.loads(out.getvalue())
    assert rec["kind"] == "simulated_execution"
    assert rec["outcome"] == "would_have_filled"


def test_simulate_cross_venue_execution_reports_would_have_filled_with_deep_market_data():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    combo = arb_scanner.best_combo(g.matched)
    assert combo["direction"] == "kalshi:SD+pmus:SF"
    # SF is the short (home) side, priced 0.40 - short_ask = 1 - long_bid,
    # so bids[0][0]=0.60 makes the derived short ladder start at 0.40
    market_data = {
        "kalshi_ladder": {g.kalshi_away_ticker: ([(0.40, 100)], [])},
        "pm_ladder": {g.pm_slug: ([(0.60, 100)], [(0.90, 100)])},  # (bids, offers)
    }
    out = io.StringIO()

    result = asyncio.run(simulate_cross_venue_execution(
        g, combo, out, detected_at=100.0, market_data=market_data, sleep=_instant_sleep))

    assert result["outcome"] == "would_have_filled"


def test_simulate_cross_venue_execution_reports_would_have_filled_at_reduced_size_when_price_holds():
    """Cross-venue mirror of the same-venue version above - leg_1
    (Kalshi) is thin at 2 contracts, leg_2 (Polymarket, derived via
    _pm_ask_ladder) is deep, so the shared fillable size is capped by
    leg_1 at 2 - but priced the same as the quote, so the smaller trade
    is still genuinely profitable."""
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    combo = arb_scanner.best_combo(g.matched)
    market_data = {
        "kalshi_ladder": {g.kalshi_away_ticker: ([(0.40, 2)], [])},  # thin - only 2 contracts
        "pm_ladder": {g.pm_slug: ([(0.60, 100)], [(0.90, 100)])},
    }
    out = io.StringIO()

    result = asyncio.run(simulate_cross_venue_execution(
        g, combo, out, detected_at=100.0, market_data=market_data, sleep=_instant_sleep))

    assert result["outcome"] == "would_have_filled"
    assert result["fill_size"] == 2
    assert result["fill_leg_1_price"] == 0.40
    assert result["fill_leg_2_price"] == 0.40
    assert result["depth_notes"]  # the diagnostic trail is kept either way


def test_simulate_cross_venue_execution_reports_missed_unprofitable_at_size_when_the_realistic_price_erases_the_edge():
    """Cross-venue mirror of the same-venue unprofitable-at-size test -
    leg_1 (Kalshi) looks cheap at the top (2 @ 0.40) but jumps hard past
    that (20 @ 0.95), so sweeping to the full target size costs enough to
    wipe out the edge entirely."""
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    combo = arb_scanner.best_combo(g.matched)
    market_data = {
        "kalshi_ladder": {g.kalshi_away_ticker: ([(0.40, 2), (0.95, 20)], [])},
        "pm_ladder": {g.pm_slug: ([(0.60, 100)], [(0.90, 100)])},
    }
    out = io.StringIO()

    result = asyncio.run(simulate_cross_venue_execution(
        g, combo, out, detected_at=100.0, market_data=market_data, sleep=_instant_sleep))

    assert result["outcome"] == "missed"
    assert result["reason"] == "unprofitable_at_size"
    assert "fill_net_edge" not in result
    fill = result["realistic_fill"]
    assert fill["fillable_contracts"] == 10
    assert fill["realistic_net_edge"] < 0


def test_simulate_cross_venue_execution_falls_back_to_insufficient_depth_when_realistic_fill_cannot_be_computed():
    """If the Polymarket side has no ladder entry at all (not just a
    thin one), no real price can be computed - falls back to the older
    'insufficient_depth' reason instead of claiming a fill or fabricating
    a realistic_fill dict from an incomplete picture."""
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    combo = arb_scanner.best_combo(g.matched)
    market_data = {
        "kalshi_ladder": {g.kalshi_away_ticker: ([(0.40, 2)], [])},  # thin, triggers the flag
        # no "pm_ladder" key at all
    }
    out = io.StringIO()

    result = asyncio.run(simulate_cross_venue_execution(
        g, combo, out, detected_at=100.0, market_data=market_data, sleep=_instant_sleep))

    assert result["outcome"] == "missed"
    assert result["reason"] == "insufficient_depth"
    assert "realistic_fill" not in result


def test_simulate_cross_venue_execution_reports_missed_when_price_moves_during_latency():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    combo = arb_scanner.best_combo(g.matched)
    # a real WS tick lands during the (faked, instant) latency window and
    # kills the edge - same scenario as the same-venue version's test
    g.matched.polymarket.sides[g.matched.home].ask = 0.90

    out = io.StringIO()
    result = asyncio.run(simulate_cross_venue_execution(
        g, combo, out, detected_at=100.0, sleep=_instant_sleep))

    assert result["outcome"] == "missed"
    assert result["reason"] == "edge_gone"


def test_simulate_cross_venue_execution_reports_missed_when_direction_flips():
    """The one genuinely NEW failure mode cross-venue has that same-venue
    structurally can't: the qualifying combo can flip to the OPPOSITE leg
    pairing during the latency window (kalshi:SD+pmus:SF -> kalshi:SF+
    pmus:SD) - a real order aimed at the ORIGINAL pairing would not have
    been the trade that's now profitable."""
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    combo = arb_scanner.best_combo(g.matched)
    assert combo["direction"] == "kalshi:SD+pmus:SF"

    # flip which direction is profitable entirely
    _set_asks(g.matched, k_away=0.90, k_home=0.40, p_away=0.40, p_home=0.90)

    out = io.StringIO()
    result = asyncio.run(simulate_cross_venue_execution(
        g, combo, out, detected_at=100.0, sleep=_instant_sleep))

    assert result["outcome"] == "missed"
    assert result["reason"] == "direction_changed"


def test_simulate_cross_venue_execution_reports_missed_when_a_leg_disappears():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    combo = arb_scanner.best_combo(g.matched)
    # moneyline checks BOTH directions, so killing only one Polymarket
    # side isn't enough to make best_combo() return None - the OTHER
    # direction doesn't need that side at all. Null both to genuinely
    # remove every combo.
    g.matched.polymarket.sides[g.matched.away].ask = None
    g.matched.polymarket.sides[g.matched.home].ask = None

    out = io.StringIO()
    result = asyncio.run(simulate_cross_venue_execution(
        g, combo, out, detected_at=100.0, sleep=_instant_sleep))

    assert result["outcome"] == "missed"
    assert result["reason"] == "no_live_ask"


def test_open_window_schedules_cross_venue_execution_when_a_loop_is_running():
    async def scenario():
        g = LiveGame(_matched())
        _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
        out = io.StringIO()
        g.recompute(out, threshold=0.03, now=100.0)
        await asyncio.sleep(0)
        return out

    out = asyncio.run(scenario())
    kinds = [json.loads(l)["kind"] for l in out.getvalue().splitlines()]
    assert "open" in kinds
    assert "simulated_execution" not in kinds  # scheduled, not run inline


def test_recompute_threads_market_data_through_to_the_scheduled_simulation():
    """End-to-end, using the REAL asyncio.sleep (not the injected fake) -
    confirms market_data passed into recompute() actually reaches the
    scheduled simulate_cross_venue_execution() call all the way through
    _open_window -> _schedule_cross_venue_execution, not just that each
    piece works correctly in isolation. Adds ~300ms of real wait time -
    a deliberate, one-time cost for a genuine end-to-end guarantee."""
    async def scenario():
        g = LiveGame(_matched())
        _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
        out = io.StringIO()
        # a hard jump past the top of book, not just a thin one - this
        # ladder shape must still be genuinely UNPROFITABLE at size (see
        # test_simulate_cross_venue_execution_reports_missed_unprofitable_
        # at_size...), not just under the FULL target size, since a
        # merely-thin-but-well-priced book now reports "would_have_filled"
        market_data = {
            "kalshi_ladder": {g.kalshi_away_ticker: ([(0.40, 2), (0.95, 20)], [])},
            "pm_ladder": {g.pm_slug: ([(0.60, 100)], [(0.90, 100)])},
        }
        g.recompute(out, threshold=0.03, now=100.0, market_data=market_data)
        await asyncio.sleep(config.SIMULATED_ORDER_LATENCY_MS / 1000 + 0.05)
        return out

    out = asyncio.run(scenario())
    sims = [json.loads(l) for l in out.getvalue().splitlines()
           if json.loads(l)["kind"] == "simulated_execution"]
    assert len(sims) == 1
    assert sims[0]["outcome"] == "missed"
    assert sims[0]["reason"] == "unprofitable_at_size"


def test_open_window_schedules_nothing_outside_a_running_loop():
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)  # no running loop here
    kinds = [json.loads(l)["kind"] for l in out.getvalue().splitlines()]
    assert kinds == ["open"]


# --- real execution from the fast path, added 2026-09-22 (Michael: "wire
# to the fast path") - LiveGame.recompute()/_open_window() now call the
# SAME real executor.execute_matched_opportunity() bot/main.py already
# uses, gated by an explicit risk_manager param that defaults to None
# (pure detection-only, unchanged) everywhere except when a caller
# passes a real one. -------------------------------------------------


def test_open_window_attempts_real_execution_when_risk_manager_given(monkeypatch):
    import bot.live_detector as live_detector_mod
    # these asks are deliberately far apart (a DISAGREEMENT) - this test is
    # about the wiring, so allow that flag through for it
    monkeypatch.setattr(config, "ALLOW_DISAGREEMENT_TRADES", True)
    # the fixture's games carry "rules text missing" flags too; this test
    # is about the execution wiring, so make the window clean
    monkeypatch.setattr(live_detector_mod.mlb_matcher, "game_flags", lambda k, p: [])
    calls = []
    monkeypatch.setattr(
        live_detector_mod.executor, "execute_matched_opportunity",
        lambda *a, **k: calls.append((a, k)))
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    fake_rm = object()
    g.recompute(out, threshold=0.03, now=100.0, risk_manager=fake_rm)
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] is g.matched
    assert args[1]["net_edge"] > 0.03  # the qualifying combo, not a stale one
    assert args[2] is fake_rm
    assert kwargs["trade_size_dollars"] == config.MAX_TRADE_SIZE_DOLLARS
    assert kwargs["source"] == "live_detector"


def test_open_window_never_attempts_real_execution_without_a_risk_manager(monkeypatch):
    import bot.live_detector as live_detector_mod
    calls = []
    monkeypatch.setattr(
        live_detector_mod.executor, "execute_matched_opportunity",
        lambda *a, **k: calls.append((a, k)))
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0)  # risk_manager defaults to None
    assert calls == []


def test_open_window_real_execution_fires_only_once_per_window_not_every_tick(monkeypatch):
    """Since 2026-10-10 every clean tick of an open window MAY attempt (see
    live_detector._maybe_execute), but at most once per
    ARB_RETRY_COOLDOWN_S per live object - a tick 1s later must not."""
    import bot.live_detector as live_detector_mod
    monkeypatch.setattr(config, "ALLOW_DISAGREEMENT_TRADES", True)
    # the fixture's games carry "rules text missing" flags too; this test
    # is about the execution wiring, so make the window clean
    monkeypatch.setattr(live_detector_mod.mlb_matcher, "game_flags", lambda k, p: [])
    calls = []
    monkeypatch.setattr(
        live_detector_mod.executor, "execute_matched_opportunity",
        lambda *a, **k: calls.append(1))
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    fake_rm = object()
    g.recompute(out, threshold=0.03, now=100.0, risk_manager=fake_rm)
    _set_asks(g.matched, k_away=0.35, k_home=0.90, p_away=0.90, p_home=0.40)  # bigger edge, same direction
    g.recompute(out, threshold=0.03, now=101.0, risk_manager=fake_rm)
    assert len(calls) == 1


def test_attempt_real_execution_catches_leg_failure_without_crashing(monkeypatch):
    import bot.live_detector as live_detector_mod

    def _boom(*a, **k):
        raise live_detector_mod.executor.LegFailure("polymarket_us leg failed")

    monkeypatch.setattr(
        live_detector_mod.executor, "execute_matched_opportunity", _boom)
    g = LiveGame(_matched())
    combo = {"net_edge": 0.05}
    live_detector_mod._attempt_real_execution(g, combo, object())  # must not raise


def test_attempt_real_execution_catches_generic_exception_without_crashing(monkeypatch):
    import bot.live_detector as live_detector_mod

    def _boom(*a, **k):
        raise RuntimeError("network blew up")

    monkeypatch.setattr(
        live_detector_mod.executor, "execute_matched_opportunity", _boom)
    g = LiveGame(_matched())
    combo = {"net_edge": 0.05}
    live_detector_mod._attempt_real_execution(g, combo, object())  # must not raise


def test_attempt_real_execution_lets_system_exit_propagate(monkeypatch):
    """The kill switch (MAX_DAILY_LOSS_DOLLARS tripping) must still stop
    this process, the same real safety mechanism bot.main already relies
    on - unlike LegFailure/generic exceptions, this is NOT caught."""
    import bot.live_detector as live_detector_mod

    def _boom(*a, **k):
        raise SystemExit("kill switch tripped")

    monkeypatch.setattr(
        live_detector_mod.executor, "execute_matched_opportunity", _boom)
    g = LiveGame(_matched())
    combo = {"net_edge": 0.05}
    with pytest.raises(SystemExit):
        live_detector_mod._attempt_real_execution(g, combo, object())


# --- same-venue market-data checks, added 2026-09-14 (same day, later) -----
# The same-venue check's own first live session found a real-looking
# recurring mispricing (mlb|SF@STL, +8.3%, size 8-9, held 570s) with the
# exact "one side frozen while the other moves" signature that started
# this whole investigation - but the same-venue path had never been given
# the recency/price-proximity/depth checks the cross-venue path already
# has. _same_venue_market_notes reuses the SAME per-leg helpers
# (_leg_trade_notes/_leg_depth_note), just with BOTH legs looked up in the
# kalshi_last_trade/kalshi_ladder maps (no Polymarket long/short
# complement to worry about here - both legs are Kalshi tickers).

_SAME_VENUE_COMBO = {
    "leg_1": "kalshi:A", "leg_1_ref": "T-A", "leg_1_price": 0.4,
    "leg_2": "kalshi:B", "leg_2_ref": "T-B", "leg_2_price": 0.4,
    "direction": "kalshi:A+kalshi:B", "net_edge": 0.15,
}


def test_same_venue_market_notes_empty_when_both_dicts_are_none():
    assert _same_venue_market_notes(_SAME_VENUE_COMBO, None, None, 100.0) == []


def test_same_venue_market_notes_flags_a_leg_with_no_recorded_trade():
    notes = _same_venue_market_notes(
        _SAME_VENUE_COMBO, {"T-A": (99.0, 0.4)}, None, 100.0)
    assert len(notes) == 1
    assert "STALE QUOTE" in notes[0] and "kalshi:B" in notes[0]


def test_same_venue_market_notes_checks_both_legs_independently():
    """Neither leg has a recent trade - both should be flagged, unlike the
    cross-venue check where only one side is ever Kalshi."""
    notes = _same_venue_market_notes(_SAME_VENUE_COMBO, {}, None, 100.0)
    assert len(notes) == 2
    assert any("kalshi:A" in n for n in notes)
    assert any("kalshi:B" in n for n in notes)


def test_same_venue_market_notes_flags_thin_depth_on_either_leg():
    notes = _same_venue_market_notes(
        _SAME_VENUE_COMBO, None,
        {"T-A": ([(0.4, 2)], []), "T-B": ([(0.4, 100)], [])}, 100.0)
    assert len(notes) == 1
    assert "THIN BOOK" in notes[0] and "kalshi:A" in notes[0]


def test_recompute_populates_sv_flags_separately_from_matched_flags():
    """The exact bug this fix targets: same-venue and cross-venue combos
    can have unrelated problems at the same moment, so they must not
    share one flags list - reusing matched.flags would leak an unrelated
    cross-venue note into a same-venue event, or vice versa."""
    g = LiveGame(_matched(flags=[]))
    _set_asks(g.matched, k_away=0.14, k_home=0.67)  # same-venue arb, no PM prices
    out = io.StringIO()
    market_data = {"kalshi_last_trade": {}}  # neither Kalshi leg has traded
    g.recompute(out, threshold=0.03, now=100.0, market_data=market_data)
    assert any("STALE QUOTE" in f for f in g.sv_flags)
    # matched.flags legitimately says the PM side is missing (there are no
    # PM prices at all in this fixture) - the point is the SAME-VENUE
    # STALE QUOTE note must not leak into that unrelated list
    assert not any("STALE QUOTE" in f for f in g.matched.flags)
    rec = json.loads(out.getvalue())
    assert any("STALE QUOTE" in f for f in rec["flags"])


# --- build_live_games -----------------------------------------------------

def test_build_live_games_wraps_each_matched_game():
    games = build_live_games([_matched(), _matched()])
    assert len(games) == 2
    assert all(isinstance(g, LiveGame) for g in games)


# ==========================================================================
# totals (over/under) — added 2026-09-11. One Kalshi ticker (not two) prices
# BOTH sides at once, so update_kalshi doesn't need the away/home branch
# LiveGame's does.
# ==========================================================================

def _matched_total():
    def nt(venue):
        sides = {
            "over": TotalSide("over", "kalshi-total-ref" if venue == "kalshi"
                              else "tsc-mlb-sd-sf-2026-09-11-8pt5", None, None, "t"),
            "under": TotalSide("under", "kalshi-total-ref" if venue == "kalshi"
                               else "tsc-mlb-sd-sf-2026-09-11-8pt5", None, None, "t"),
        }
        ref = "kalshi-total-ref" if venue == "kalshi" else "tsc-mlb-sd-sf-2026-09-11-8pt5"
        return NormalizedTotal(venue=venue, sport="mlb", game_date=date(2026, 9, 11),
                               away="SD", home="SF", line=8.5, event_ref=ref, sides=sides,
                               match_key="mlbtotal|2026-09-11|SD-SF|8.5",
                               game_key="mlbtotal|2026-09-11|SD@SF|8.5")
    return MatchedTotal(match_key="mlbtotal|2026-09-11|SD-SF|8.5",
                        game_date=date(2026, 9, 11), away="SD", home="SF", line=8.5,
                        kalshi=nt("kalshi"), polymarket=nt("polymarket_us"), flags=[])


def test_total_update_kalshi_sets_both_sides_from_one_book():
    t = LiveTotal(_matched_total())
    book = KalshiBook(t.kalshi_ticker)
    book.apply_snapshot({"market_ticker": t.kalshi_ticker,
                         "yes": [[55, 50]], "no": [[47, 10]]}, seq=1)
    t.update_kalshi(t.kalshi_ticker, book)
    assert t.matched.kalshi.sides["over"].ask == 0.53   # 100 - 47 (no bid)
    assert t.matched.kalshi.sides["under"].ask == 0.45  # 100 - 55 (yes bid)
    assert t.matched.kalshi.sides["under"].ask_size == 50


def test_total_update_polymarket_over_is_long_under_is_short():
    t = LiveTotal(_matched_total())
    book = PMBook(t.pm_slug)
    book.apply({"marketSlug": t.pm_slug,
               "bids": [{"px": {"value": "0.4600"}, "qty": "100.0"}],
               "offers": [{"px": {"value": "0.4650"}, "qty": "50.0"}]})
    t.update_polymarket(book)
    assert t.matched.polymarket.sides["over"].ask == 0.465
    assert t.matched.polymarket.sides["under"].ask == 0.54


def test_total_recompute_opens_and_closes_a_window():
    t = LiveTotal(_matched_total())
    t.matched.kalshi.sides["over"].ask = 0.40
    t.matched.kalshi.sides["under"].ask = 0.90
    t.matched.polymarket.sides["over"].ask = 0.90
    t.matched.polymarket.sides["under"].ask = 0.40
    out = io.StringIO()
    t.recompute(out, threshold=0.03, now=100.0)
    assert t.window_open_since == 100.0

    t.matched.polymarket.sides["under"].ask = 0.90  # edge collapses
    t.recompute(out, threshold=0.03, now=120.0)
    assert t.window_open_since is None
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l["kind"] for l in lines] == ["open", "close"]
    assert lines[1]["duration_s"] == 20.0
    assert lines[1]["game_key"] == "mlbtotal|2026-09-11|SD@SF|8.5"


def test_build_live_totals_wraps_each_matched_total():
    totals = build_live_totals([_matched_total(), _matched_total()])
    assert len(totals) == 2
    assert all(isinstance(t, LiveTotal) for t in totals)


# ==========================================================================
# spread (run line) — added 2026-09-11. The one thing totals doesn't need:
# which physical Polymarket side prices "cover" flips per market, so
# update_polymarket must respect matched.polymarket.cover_is_long rather
# than assuming long==cover — tested BOTH ways below, since a bug here
# would silently invert every spread edge computed.
# ==========================================================================

def _matched_spread(*, cover_is_long):
    def ns(venue):
        ref = "kalshi-spread-ref" if venue == "kalshi" else "asc-mlb-sd-sf-2026-09-11-x"
        sides = {
            "cover": SpreadSide("cover", ref, None, None, "t"),
            "no_cover": SpreadSide("no_cover", ref, None, None, "t"),
        }
        kwargs = {}
        if venue == "polymarket_us":
            kwargs["cover_is_long"] = cover_is_long
        return NormalizedSpread(venue=venue, sport="mlb", game_date=date(2026, 9, 11),
                                away="SD", home="SF", team="SD", line=1.5,
                                event_ref=ref, sides=sides,
                                match_key="mlbspread|2026-09-11|SD|1.5",
                                game_key="mlbspread|2026-09-11|SD@SF|SD+1.5", **kwargs)
    return MatchedSpread(match_key="mlbspread|2026-09-11|SD|1.5",
                         game_date=date(2026, 9, 11), away="SD", home="SF",
                         team="SD", line=1.5,
                         kalshi=ns("kalshi"), polymarket=ns("polymarket_us"), flags=[])


def test_spread_update_kalshi_sets_both_sides_from_one_book():
    s = LiveSpread(_matched_spread(cover_is_long=True))
    book = KalshiBook(s.kalshi_ticker)
    book.apply_snapshot({"market_ticker": s.kalshi_ticker,
                         "yes": [[20, 40]], "no": [[78, 15]]}, seq=1)
    s.update_kalshi(s.kalshi_ticker, book)
    assert s.matched.kalshi.sides["cover"].ask == 0.22      # 100 - 78 (no bid)
    assert s.matched.kalshi.sides["no_cover"].ask == 0.80   # 100 - 20 (yes bid)


def test_spread_update_polymarket_when_cover_is_the_long_side():
    s = LiveSpread(_matched_spread(cover_is_long=True))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.3500"}, "qty": "80.0"}],
               "offers": [{"px": {"value": "0.3600"}, "qty": "60.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["cover"].ask == 0.36      # long_ask
    assert s.matched.polymarket.sides["no_cover"].ask == 0.65   # short_ask


def test_spread_update_polymarket_when_cover_is_the_short_side():
    # the case a naive "long is always cover" implementation gets backwards
    s = LiveSpread(_matched_spread(cover_is_long=False))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.7200"}, "qty": "80.0"}],
               "offers": [{"px": {"value": "0.7300"}, "qty": "60.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["cover"].ask == 0.28      # short_ask, NOT long_ask
    assert s.matched.polymarket.sides["no_cover"].ask == 0.73   # long_ask


def test_spread_recompute_opens_and_closes_a_window():
    s = LiveSpread(_matched_spread(cover_is_long=True))
    s.matched.kalshi.sides["cover"].ask = 0.20
    s.matched.kalshi.sides["no_cover"].ask = 0.82
    s.matched.polymarket.sides["cover"].ask = 0.30
    s.matched.polymarket.sides["no_cover"].ask = 0.62
    out = io.StringIO()
    s.recompute(out, threshold=0.03, now=100.0)
    assert s.window_open_since == 100.0

    s.matched.polymarket.sides["no_cover"].ask = 0.82  # edge collapses
    s.recompute(out, threshold=0.03, now=108.0)
    assert s.window_open_since is None
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l["kind"] for l in lines] == ["open", "close"]
    assert lines[1]["duration_s"] == 8.0
    assert lines[1]["game_key"] == "mlbspread|2026-09-11|SD@SF|SD+1.5"


def test_build_live_spreads_wraps_each_matched_spread():
    spreads = build_live_spreads([_matched_spread(cover_is_long=True),
                                  _matched_spread(cover_is_long=False)])
    assert len(spreads) == 2
    assert all(isinstance(s, LiveSpread) for s in spreads)


# ==========================================================================
# first 5 innings (F5) — added 2026-09-11. Same shape as totals/spread
# above, on the F5 window. F5 winner's sides are already "yes"/"no", and
# (unlike spread) Polymarket's long side is always Yes here - no
# cover_is_long-style decode needed for it.
# ==========================================================================

def _matched_f5_winner():
    def nw(venue):
        ref = "kalshi-f5win-ref" if venue == "kalshi" else "atc-mlb-sd-sf-2026-09-11-f5-draw"
        sides = {
            "yes": SpreadSide("yes", ref, None, None, "t"),
            "no": SpreadSide("no", ref, None, None, "t"),
        }
        return NormalizedF5Winner(venue=venue, sport="mlb", game_date=date(2026, 9, 11),
                                  away="SD", home="SF", outcome=TIE, event_ref=ref,
                                  sides=sides, match_key="mlbf5win|2026-09-11|SD-SF|TIE",
                                  game_key="mlbf5win|2026-09-11|SD@SF|TIE")
    return MatchedF5Winner(match_key="mlbf5win|2026-09-11|SD-SF|TIE",
                           game_date=date(2026, 9, 11), away="SD", home="SF",
                           outcome=TIE, kalshi=nw("kalshi"),
                           polymarket=nw("polymarket_us"), flags=[])


def test_f5_winner_update_kalshi_sets_both_sides_from_one_book():
    w = LiveF5Winner(_matched_f5_winner())
    book = KalshiBook(w.kalshi_ticker)
    book.apply_snapshot({"market_ticker": w.kalshi_ticker,
                         "yes": [[16, 40]], "no": [[87, 15]]}, seq=1)
    w.update_kalshi(w.kalshi_ticker, book)
    assert w.matched.kalshi.sides["yes"].ask == 0.13    # 100 - 87 (no bid)
    assert w.matched.kalshi.sides["no"].ask == 0.84     # 100 - 16 (yes bid)


def test_f5_winner_update_polymarket_long_is_always_yes():
    w = LiveF5Winner(_matched_f5_winner())
    book = PMBook(w.pm_slug)
    book.apply({"marketSlug": w.pm_slug,
               "bids": [{"px": {"value": "0.1300"}, "qty": "80.0"}],
               "offers": [{"px": {"value": "0.1600"}, "qty": "60.0"}]})
    w.update_polymarket(book)
    assert w.matched.polymarket.sides["yes"].ask == 0.16    # long_ask
    assert w.matched.polymarket.sides["no"].ask == 0.87     # short_ask


def test_f5_winner_recompute_opens_and_closes_a_window():
    w = LiveF5Winner(_matched_f5_winner())
    w.matched.kalshi.sides["yes"].ask = 0.10
    w.matched.kalshi.sides["no"].ask = 0.94
    w.matched.polymarket.sides["yes"].ask = 0.20
    w.matched.polymarket.sides["no"].ask = 0.85
    out = io.StringIO()
    w.recompute(out, threshold=0.03, now=100.0)
    assert w.window_open_since == 100.0

    w.matched.polymarket.sides["no"].ask = 0.94  # edge collapses
    w.recompute(out, threshold=0.03, now=112.0)
    assert w.window_open_since is None
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l["kind"] for l in lines] == ["open", "close"]
    assert lines[1]["duration_s"] == 12.0
    assert lines[1]["game_key"] == "mlbf5win|2026-09-11|SD@SF|TIE"


def test_build_live_f5_winners_wraps_each_matched_f5_winner():
    winners = build_live_f5_winners([_matched_f5_winner(), _matched_f5_winner()])
    assert len(winners) == 2
    assert all(isinstance(w, LiveF5Winner) for w in winners)


def _matched_f5_total():
    def nt(venue):
        ref = "kalshi-f5total-ref" if venue == "kalshi" else "tsc-mlb-sd-sf-2026-09-11-f5-2pt5"
        sides = {
            "over": TotalSide("over", ref, None, None, "t"),
            "under": TotalSide("under", ref, None, None, "t"),
        }
        return NormalizedF5Total(venue=venue, sport="mlb", game_date=date(2026, 9, 11),
                                 away="SD", home="SF", line=2.5, event_ref=ref,
                                 sides=sides, match_key="mlbf5total|2026-09-11|SD-SF|2.5",
                                 game_key="mlbf5total|2026-09-11|SD@SF|2.5")
    return MatchedF5Total(match_key="mlbf5total|2026-09-11|SD-SF|2.5",
                          game_date=date(2026, 9, 11), away="SD", home="SF", line=2.5,
                          kalshi=nt("kalshi"), polymarket=nt("polymarket_us"), flags=[])


def test_f5_total_update_kalshi_sets_both_sides_from_one_book():
    t = LiveF5Total(_matched_f5_total())
    book = KalshiBook(t.kalshi_ticker)
    book.apply_snapshot({"market_ticker": t.kalshi_ticker,
                         "yes": [[48, 50]], "no": [[54, 10]]}, seq=1)
    t.update_kalshi(t.kalshi_ticker, book)
    assert t.matched.kalshi.sides["over"].ask == 0.46
    assert t.matched.kalshi.sides["under"].ask == 0.52


def test_build_live_f5_totals_wraps_each_matched_f5_total():
    totals = build_live_f5_totals([_matched_f5_total(), _matched_f5_total()])
    assert len(totals) == 2
    assert all(isinstance(t, LiveF5Total) for t in totals)


def _matched_f5_spread(*, cover_is_long):
    def ns(venue):
        ref = "kalshi-f5spread-ref" if venue == "kalshi" else "asc-mlb-sd-sf-2026-09-11-f5-x"
        sides = {
            "cover": SpreadSide("cover", ref, None, None, "t"),
            "no_cover": SpreadSide("no_cover", ref, None, None, "t"),
        }
        kwargs = {}
        if venue == "polymarket_us":
            kwargs["cover_is_long"] = cover_is_long
        return NormalizedF5Spread(venue=venue, sport="mlb", game_date=date(2026, 9, 11),
                                  away="SD", home="SF", team="SD", line=1.5,
                                  event_ref=ref, sides=sides,
                                  match_key="mlbf5spread|2026-09-11|SD|1.5",
                                  game_key="mlbf5spread|2026-09-11|SD@SF|SD+1.5", **kwargs)
    return MatchedF5Spread(match_key="mlbf5spread|2026-09-11|SD|1.5",
                           game_date=date(2026, 9, 11), away="SD", home="SF",
                           team="SD", line=1.5,
                           kalshi=ns("kalshi"), polymarket=ns("polymarket_us"), flags=[])


def test_f5_spread_update_polymarket_when_cover_is_the_long_side():
    s = LiveF5Spread(_matched_f5_spread(cover_is_long=True))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.3500"}, "qty": "80.0"}],
               "offers": [{"px": {"value": "0.3600"}, "qty": "60.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["cover"].ask == 0.36
    assert s.matched.polymarket.sides["no_cover"].ask == 0.65


def test_f5_spread_update_polymarket_when_cover_is_the_short_side():
    # the case a naive "long is always cover" implementation gets backwards
    s = LiveF5Spread(_matched_f5_spread(cover_is_long=False))
    book = PMBook(s.pm_slug)
    book.apply({"marketSlug": s.pm_slug,
               "bids": [{"px": {"value": "0.7200"}, "qty": "80.0"}],
               "offers": [{"px": {"value": "0.7300"}, "qty": "60.0"}]})
    s.update_polymarket(book)
    assert s.matched.polymarket.sides["cover"].ask == 0.28
    assert s.matched.polymarket.sides["no_cover"].ask == 0.73


def test_build_live_f5_spreads_wraps_each_matched_f5_spread():
    spreads = build_live_f5_spreads([_matched_f5_spread(cover_is_long=True),
                                     _matched_f5_spread(cover_is_long=False)])
    assert len(spreads) == 2
    assert all(isinstance(s, LiveF5Spread) for s in spreads)


# --- run()'s initial-ingest retry loop, added 2026-09-19 -------------------
# REAL BUG found live: run() used to call _ingest_all() exactly once and
# return immediately (silently ending the whole always-on process) if it
# came back empty - which a Kalshi/Polymarket rate-limit burst produces
# identically to a genuinely quiet moment. Confirmed live: all 4 always-on
# processes restarting together tripped Kalshi's 429 on every one of ~35
# families within the same couple seconds, and live_detector just exited.
# These tests exercise the fix via the public `stop` event rather than
# faking the WebSocket layer that follows a successful ingest - the retry
# loop itself, and its clean-shutdown path, are what changed.

def test_run_retries_the_initial_ingest_instead_of_returning_immediately(monkeypatch):
    from bot import live_detector as ld

    calls = []

    def _fake_ingest_all():
        calls.append(1)
        return []  # always empty - simulates a sustained rate-limit/quiet period

    monkeypatch.setattr(ld, "_ingest_all", _fake_ingest_all)
    monkeypatch.setattr(config, "LIVE_DETECTOR_INITIAL_INGEST_RETRY_S", 0.01)

    stop = asyncio.Event()

    async def _stop_soon():
        await asyncio.sleep(0.05)  # let a few retries happen first
        stop.set()

    async def _main():
        await asyncio.gather(ld.run(stop=stop), _stop_soon())

    asyncio.run(_main())
    assert len(calls) >= 2  # the old code would have called this exactly once


def test_run_stop_event_interrupts_the_retry_wait_immediately(monkeypatch):
    from bot import live_detector as ld

    monkeypatch.setattr(ld, "_ingest_all", lambda: [])
    # A slow retry delay that would time out the test below if the stop
    # event didn't interrupt the wait immediately.
    monkeypatch.setattr(config, "LIVE_DETECTOR_INITIAL_INGEST_RETRY_S", 5)
    stop = asyncio.Event()
    stop.set()

    async def _main():
        await asyncio.wait_for(ld.run(stop=stop), timeout=1.0)

    asyncio.run(_main())  # must return well within 1s, not wait the full 5s


def test_run_proceeds_once_the_ingest_eventually_returns_something(monkeypatch):
    """The retry loop must actually stop retrying once _ingest_all()
    returns something - proven by reaching (and erroring inside) the code
    that follows the loop, rather than looping forever."""
    from bot import live_detector as ld

    calls = []

    def _fake_ingest_all():
        calls.append(1)
        if len(calls) < 3:
            return []
        raise RuntimeError("reached-post-loop-code")  # marker, not a real crash

    monkeypatch.setattr(ld, "_ingest_all", _fake_ingest_all)
    monkeypatch.setattr(config, "LIVE_DETECTOR_INITIAL_INGEST_RETRY_S", 0.01)

    with pytest.raises(RuntimeError, match="reached-post-loop-code"):
        asyncio.run(ld.run())

    assert len(calls) == 3


def test_run_rebuilds_the_roster_periodically_instead_of_running_once_forever(monkeypatch):
    """REAL BUG found live 2026-09-20: the roster used to be built ONCE
    and the WebSocket streams then ran forever against that fixed
    snapshot - a real session logged zero window events across ~9 hours
    because games that started/finished after startup were invisible for
    the rest of the run. Proves the fix: a non-empty roster still leads
    to _ingest_all() being called AGAIN after LIVE_DETECTOR_RESCAN_SECONDS,
    not just once."""
    from bot import live_detector as ld

    class _FakeLive:
        kalshi_ticker = "K-TICKER"
        pm_slug = "pm-slug"

    calls = []

    def _fake_ingest_all():
        calls.append(1)
        return [_FakeLive()]

    class _FakeStream:
        def __init__(self, *a, **k):
            pass

        async def run(self, stop=None):
            if stop is not None:
                await stop.wait()
            else:
                await asyncio.sleep(3600)

        def stop(self):
            pass

    monkeypatch.setattr(ld, "_ingest_all", _fake_ingest_all)
    monkeypatch.setattr(ld, "KalshiOrderBookStream", _FakeStream)
    monkeypatch.setattr(ld, "PolymarketOrderBookStream", _FakeStream)
    monkeypatch.setattr(config, "LIVE_DETECTOR_RESCAN_SECONDS", 0.01)

    stop = asyncio.Event()

    async def _stop_soon():
        await asyncio.sleep(0.05)  # let a couple rescans happen first
        stop.set()

    async def _main():
        await asyncio.gather(ld.run(stop=stop), _stop_soon())

    asyncio.run(_main())
    assert len(calls) >= 2  # the old code would have called this exactly once



# --- 2026-10-10: clean-only trading, per-tick attempts, retry cooldown ---

def test_disagreement_window_does_not_trade_by_default(monkeypatch):
    import bot.live_detector as live_detector_mod
    monkeypatch.setattr(config, "ALLOW_DISAGREEMENT_TRADES", False)
    calls = []
    monkeypatch.setattr(live_detector_mod.executor, "execute_matched_opportunity",
                        lambda *a, **k: calls.append(1))
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    g.recompute(io.StringIO(), threshold=0.03, now=100.0, risk_manager=object())
    assert any(f.startswith("DISAGREEMENT") for f in g.matched.flags)
    assert calls == []


def test_open_window_retries_on_a_later_clean_tick_after_the_cooldown(monkeypatch):
    import bot.live_detector as live_detector_mod
    monkeypatch.setattr(config, "ALLOW_DISAGREEMENT_TRADES", True)
    monkeypatch.setattr(config, "ARB_RETRY_COOLDOWN_S", 20.0)
    monkeypatch.setattr(live_detector_mod.mlb_matcher, "game_flags", lambda k, p: [])
    calls = []
    monkeypatch.setattr(live_detector_mod.executor, "execute_matched_opportunity",
                        lambda *a, **k: calls.append(1))
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    out = io.StringIO()
    g.recompute(out, threshold=0.03, now=100.0, risk_manager=object())
    g.recompute(out, threshold=0.03, now=110.0, risk_manager=object())  # in cooldown
    g.recompute(out, threshold=0.03, now=125.0, risk_manager=object())  # past it
    assert len(calls) == 2


def test_maybe_execute_skips_flagged_ticks_and_non_allow_listed_families(monkeypatch):
    import bot.live_detector as live_detector_mod
    calls = []
    monkeypatch.setattr(live_detector_mod, "_attempt_real_execution",
                        lambda *a, **k: calls.append(1))
    g = LiveGame(_matched())
    g.matched.flags = ["STALE QUOTE: kalshi:X no real trade in 9s"]
    live_detector_mod._maybe_execute(g, {}, object(), 100.0)
    other = type("LiveTotalLike", (), {})()
    other.matched = type("M", (), {"flags": []})()
    live_detector_mod._maybe_execute(other, {}, object(), 100.0)
    assert calls == []
    g.matched.flags = []
    live_detector_mod._maybe_execute(g, {}, object(), 100.0)
    assert calls == [1]


# --- 2026-10-10: derive_exec_map - the order mapping is derived from each
# object's OWN streaming code, so it can never disagree with the prices the
# detector sees. These pin the shapes that matter. ---

def test_exec_map_moneyline_both_teams_are_kalshi_yes_on_their_own_tickers():
    import bot.live_detector as ld
    g = LiveGame(_matched())
    m = ld.derive_exec_map(g)
    assert m is not None
    assert {kind for _, kind in m["kalshi"].values()} == {"yes"}
    assert m["kalshi"]["SD"][0] == g.kalshi_away_ticker
    assert m["kalshi"]["SF"][0] == g.kalshi_home_ticker
    assert {kind for _, kind in m["pm"].values()} == {"long", "short"}


@pytest.mark.parametrize("cover_is_long", [True, False])
def test_exec_map_spread_follows_the_decoded_orientation(cover_is_long):
    import bot.live_detector as ld
    m = ld.derive_exec_map(LiveSpread(_matched_spread(cover_is_long=cover_is_long)))
    assert m["kalshi"]["cover"][1] == "yes" and m["kalshi"]["no_cover"][1] == "no"
    assert m["pm"]["cover"][1] == ("long" if cover_is_long else "short")
    assert m["pm"]["no_cover"][1] == ("short" if cover_is_long else "long")


def test_exec_map_is_none_for_an_object_whose_sides_cannot_be_derived():
    import bot.live_detector as ld
    g = LiveGame(_matched())
    g.update_polymarket = lambda book: None   # never prices anything
    assert ld.derive_exec_map(g) is None


def test_exec_map_does_not_mutate_the_live_object():
    import bot.live_detector as ld
    g = LiveGame(_matched())
    _set_asks(g.matched, k_away=0.40, k_home=0.61, p_away=0.38, p_home=0.62)
    ld.derive_exec_map(g)
    assert g.matched.kalshi.sides["SD"].ask == 0.40
    assert g.matched.polymarket.sides["SF"].ask == 0.62


def test_fast_path_passes_the_derived_leg_map_to_the_executor(monkeypatch):
    import bot.live_detector as ld
    seen = {}
    monkeypatch.setattr(ld.executor, "execute_matched_opportunity",
                        lambda matched, combo, rm, **k: seen.update(k))
    s = LiveSpread(_matched_spread(cover_is_long=False))
    s.exec_map = ld.derive_exec_map(s)
    combo = {"leg_1": "kalshi:cover", "leg_2": "polymarket_us:no_cover"}
    ld._attempt_real_execution(s, combo, risk_manager=object())
    assert seen["leg_map"] == {"kalshi_ref": "kalshi-spread-ref", "kalshi_side": "yes",
                               "poly_ref": "asc-mlb-sd-sf-2026-09-11-x", "poly_side": "long"}


# --- 2026-10-11: per-window tradeability counters on close records -------

def test_flag_kind_categories():
    import bot.live_detector as ld
    assert ld._flag_kind("DISAGREEMENT SD ask 7c apart (Kalshi 0.40)") == "DISAGREEMENT"
    assert ld._flag_kind("STALE QUOTE: kalshi:SD no real trade in 9s") == "STALE QUOTE"
    assert ld._flag_kind("THIN BOOK: kalshi:SD filling 10 contracts") == "THIN BOOK"
    assert ld._flag_kind("polymarket_us: SD: no live ask quoted") == "polymarket_us"


def test_close_record_reports_ticks_clean_ticks_and_block_reasons(monkeypatch):
    import json as _json
    import bot.live_detector as ld
    monkeypatch.setattr(ld, "_attempt_real_execution", lambda *a, **k: None)
    monkeypatch.setattr(config, "ARB_RETRY_COOLDOWN_S", 0.0)
    flags_seq = iter([["STALE QUOTE: kalshi:SD no real trade in 9s"], [], [], []])
    monkeypatch.setattr(ld.mlb_matcher, "game_flags", lambda k, p: list(next(flags_seq)))
    g = LiveGame(_matched())
    out = io.StringIO()
    _set_asks(g.matched, k_away=0.40, k_home=0.90, p_away=0.90, p_home=0.40)
    for now in (100.0, 101.0, 102.0):          # open (stale) + 2 clean ticks
        g.recompute(out, threshold=0.03, now=now, risk_manager=object())
    _set_asks(g.matched, k_away=0.60, k_home=0.90, p_away=0.90, p_home=0.60)
    g.recompute(out, threshold=0.03, now=103.0, risk_manager=object())   # closes
    close = [_json.loads(l) for l in out.getvalue().splitlines() if '"close"' in l][-1]
    assert close["exec_ticks"] == 3 and close["exec_clean_ticks"] == 2
    assert close["exec_block_reasons"] == {"STALE QUOTE": 1}
