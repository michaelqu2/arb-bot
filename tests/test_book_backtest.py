"""
Adversarial tests for bot/book_backtest.py. Plain pytest functions with
`_`-prefixed factory helpers building raw event dicts shaped like real
SportsGameOdds API responses (see bot/sharp_odds_client.py's docstring
for what's been confirmed live), matching this repo's existing style
(e.g. test_nfl_ingest.py).
"""

import pytest

from bot.book_backtest import (
    brier_score,
    collect_predictions,
    filter_competitive,
    moneyline_predictions,
    spread_predictions,
    summarize,
    total_predictions,
)

BOOK = "draftkings"


def _odd(book_odds, byBookmaker_odds=None, **extra):
    entry = {"bookOdds": book_odds}
    entry.update(extra)
    if byBookmaker_odds is not None:
        entry["byBookmaker"] = {BOOK: {"odds": byBookmaker_odds}}
    else:
        entry["byBookmaker"] = {}
    return entry


def _event(home_pts=24, away_pts=17, completed=True,
           home_ml=-150, away_ml=+130,
           home_spread_line=-3.5, home_spread_odds=-110,
           away_spread_line=+3.5, away_spread_odds=-110,
           total_line=44.5, over_odds=-110, under_odds=-110,
           include_moneyline=True, include_spread=True, include_total=True):
    odds = {}
    if include_moneyline:
        odds["points-home-game-ml-home"] = _odd(home_ml, home_ml)
        odds["points-away-game-ml-away"] = _odd(away_ml, away_ml)
    if include_spread:
        odds["points-home-game-sp-home"] = _odd(
            home_spread_odds, home_spread_odds, bookSpread=str(home_spread_line))
        odds["points-away-game-sp-away"] = _odd(
            away_spread_odds, away_spread_odds, bookSpread=str(away_spread_line))
    if include_total:
        odds["points-all-game-ou-over"] = _odd(
            over_odds, over_odds, bookOverUnder=str(total_line))
        odds["points-all-game-ou-under"] = _odd(
            under_odds, under_odds, bookOverUnder=str(total_line))
    return {
        "eventID": "evt1",
        "status": {"completed": completed},
        "results": {"game": {"home": {"points": home_pts}, "away": {"points": away_pts}}},
        "odds": odds,
    }


# --- moneyline_predictions ---------------------------------------------


def test_moneyline_home_win_produces_two_agreeing_predictions():
    preds = moneyline_predictions(_event(home_pts=24, away_pts=17), BOOK)
    assert len(preds) == 2
    home = next(p for p in preds if p.fair_prob > 0.5)
    away = next(p for p in preds if p is not home)
    assert home.outcome is True
    assert away.outcome is False
    assert home.fair_prob + away.fair_prob == pytest.approx(1.0)


def test_moneyline_tie_is_excluded_as_a_push():
    preds = moneyline_predictions(_event(home_pts=20, away_pts=20), BOOK)
    assert preds == []


def test_moneyline_missing_book_quote_returns_empty():
    ev = _event()
    ev["odds"]["points-home-game-ml-home"]["byBookmaker"] = {}
    assert moneyline_predictions(ev, BOOK) == []


def test_moneyline_missing_odds_entries_returns_empty():
    ev = _event(include_moneyline=False)
    assert moneyline_predictions(ev, BOOK) == []


def test_moneyline_unfinished_game_returns_empty():
    ev = _event(completed=False)
    ev["results"] = {}
    assert moneyline_predictions(ev, BOOK) == []


def test_moneyline_wrong_book_not_present_returns_empty():
    preds = moneyline_predictions(_event(), "fanduel")
    assert preds == []


# --- spread_predictions --------------------------------------------------


def test_spread_home_covers():
    # home -3.5, wins by 7 -> home covers, away does not
    preds = spread_predictions(_event(home_pts=24, away_pts=17, home_spread_line=-3.5,
                                       away_spread_line=+3.5), BOOK)
    assert len(preds) == 2
    # order is [home, away] per spread_predictions - home covered here
    assert preds[0].outcome is True
    assert preds[1].outcome is False


def test_spread_home_fails_to_cover():
    # home -3.5, wins by only 1 -> does NOT cover, away covers instead
    preds = spread_predictions(_event(home_pts=18, away_pts=17, home_spread_line=-3.5,
                                       away_spread_line=+3.5), BOOK)
    assert len(preds) == 2
    assert preds[0].outcome is False  # home
    assert preds[1].outcome is True   # away


def test_spread_push_is_excluded():
    # home -3.5 exactly, wins by exactly 3.5 -> push (only possible with a
    # non-half-point line, but the function must handle it if it happens)
    preds = spread_predictions(_event(home_pts=21, away_pts=17, home_spread_line=-4,
                                       away_spread_line=+4), BOOK)
    assert preds == []


def test_spread_missing_line_field_returns_empty():
    ev = _event()
    del ev["odds"]["points-home-game-sp-home"]["bookSpread"]
    assert spread_predictions(ev, BOOK) == []


def test_spread_missing_odds_entries_returns_empty():
    ev = _event(include_spread=False)
    assert spread_predictions(ev, BOOK) == []


# --- total_predictions ----------------------------------------------------


def test_total_over_hits():
    preds = total_predictions(_event(home_pts=24, away_pts=24, total_line=44.5), BOOK)
    assert len(preds) == 2
    over = next(p for p in preds if p.outcome is True)
    under = next(p for p in preds if p is not over)
    assert over.fair_prob + under.fair_prob == pytest.approx(1.0)


def test_total_under_hits():
    preds = total_predictions(_event(home_pts=10, away_pts=10, total_line=44.5), BOOK)
    assert len(preds) == 2
    # order is [over, under] per total_predictions - under hit here
    assert preds[0].outcome is False
    assert preds[1].outcome is True


def test_total_push_is_excluded():
    preds = total_predictions(_event(home_pts=22, away_pts=22, total_line=44.0), BOOK)
    assert preds == []


def test_total_missing_line_field_returns_empty():
    ev = _event()
    del ev["odds"]["points-all-game-ou-over"]["bookOverUnder"]
    assert total_predictions(ev, BOOK) == []


# --- collect_predictions ---------------------------------------------------


def test_collect_predictions_skips_unstarted_or_unfinished_events():
    unfinished = _event(completed=False)
    unfinished["results"] = {}
    preds = collect_predictions([unfinished], [BOOK])
    assert preds == []


def test_collect_predictions_runs_all_requested_markets():
    preds = collect_predictions([_event()], [BOOK], markets=("moneyline", "spread", "total"))
    markets = {p.market for p in preds}
    assert markets == {"moneyline", "spread", "total"}


# --- brier_score / summarize -----------------------------------------------


def test_brier_score_of_perfect_predictions_is_zero():
    from bot.book_backtest import Prediction
    preds = [
        Prediction("b", "moneyline", 1.0, True, "e1"),
        Prediction("b", "moneyline", 0.0, False, "e2"),
    ]
    assert brier_score(preds) == pytest.approx(0.0)


def test_brier_score_of_always_50_50_is_quarter():
    from bot.book_backtest import Prediction
    preds = [
        Prediction("b", "moneyline", 0.5, True, "e1"),
        Prediction("b", "moneyline", 0.5, False, "e2"),
    ]
    assert brier_score(preds) == pytest.approx(0.25)


def test_brier_score_of_empty_list_is_none_not_zero():
    assert brier_score([]) is None


def test_summarize_groups_by_book_and_market():
    from bot.book_backtest import Prediction
    preds = [
        Prediction("draftkings", "moneyline", 0.6, True, "e1"),
        Prediction("draftkings", "moneyline", 0.4, False, "e1"),
        Prediction("fanduel", "total", 0.55, True, "e2"),
    ]
    summary = summarize(preds)
    assert set(summary.keys()) == {("draftkings", "moneyline"), ("fanduel", "total")}
    assert summary[("draftkings", "moneyline")]["n"] == 2
    assert summary[("fanduel", "total")]["n"] == 1


# --- filter_competitive -----------------------------------------------------


def test_filter_competitive_excludes_lopsided_blowout_predictions():
    from bot.book_backtest import Prediction
    preds = [
        Prediction("b", "moneyline", 0.97, True, "blowout"),   # FCS-vs-P5 favorite
        Prediction("b", "moneyline", 0.03, False, "blowout"),
        Prediction("b", "moneyline", 0.55, True, "close_game"),
        Prediction("b", "moneyline", 0.45, False, "close_game"),
    ]
    kept = filter_competitive(preds)
    assert {p.event_id for p in kept} == {"close_game"}


def test_filter_competitive_uses_the_predictions_own_fair_prob_not_the_outcome():
    # a confident prediction that turned out WRONG must still be excluded -
    # filtering must never peek at .outcome (that would be look-ahead bias).
    from bot.book_backtest import Prediction
    preds = [Prediction("b", "moneyline", 0.95, False, "upset")]
    assert filter_competitive(preds) == []


def test_filter_competitive_band_is_configurable():
    from bot.book_backtest import Prediction
    preds = [Prediction("b", "moneyline", 0.70, True, "e1")]
    assert filter_competitive(preds, band=0.15) == []
    assert filter_competitive(preds, band=0.25) == preds
