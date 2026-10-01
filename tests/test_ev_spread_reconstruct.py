"""
Adversarial tests for bot/ev_spread_reconstruct.py — the fix for a real,
live-confirmed finding (2026-09-15): Kalshi's spread ladder is a
magnitude-only "TEAM wins by more than N" proposition, which only equals
the standard signed spread bet for the favorite. Matching the underdog's
own raw ticker against sharp books' signed-line consensus produced a
fake, systematic 20-40 percentage point "edge" on nearly every NFL/CFB
spread row. See that module's docstring for the full derivation.

Plain pytest functions with `_`-prefixed factory helpers, matching this
repo's existing style (e.g. test_nfl_ingest.py).
"""

from datetime import date

from bot.ev_spread_reconstruct import reconstruct_kalshi_spread_covers
from bot.nfl_ingest import NormalizedSpread, SpreadSide, _spread_game_key, _spread_match_key


def _kalshi_spread(team, away, home, line, cover_ask, no_cover_ask, ticker):
    sides = {
        "cover": SpreadSide(side="cover", ref=ticker, bid=None, ask=cover_ask,
                            price_source="kalshi_top_of_book"),
        "no_cover": SpreadSide(side="no_cover", ref=ticker, bid=None, ask=no_cover_ask,
                               price_source="kalshi_top_of_book"),
    }
    return NormalizedSpread(
        venue="kalshi", sport="nfl", game_date=date(2026, 9, 20), away=away, home=home,
        team=team, line=line, event_ref=ticker, sides=sides,
        match_key=_spread_match_key(date(2026, 9, 20), team, line),
        game_key=_spread_game_key(date(2026, 9, 20), away, home, team, line),
    )


def _colts_chiefs_pair(mag=6.5):
    # real live numbers, 2026-09-20 Colts @ Chiefs: Chiefs favored, their
    # own "wins by more than 6.5" ask (0.52) IS the real market line;
    # Colts' own "wins by more than 6.5" ask (0.14) is a different,
    # much-less-likely proposition (an outright blowout upset).
    chiefs = _kalshi_spread("chiefs", "colts", "chiefs", mag, 0.52, 0.48,
                            "KXNFLSPREAD-26SEP20INDKC-KC7")
    colts = _kalshi_spread("colts", "colts", "chiefs", mag, 0.14, 0.86,
                           "KXNFLSPREAD-26SEP20INDKC-IND7")
    return chiefs, colts


def test_reconstructs_four_signed_records_from_one_pair():
    chiefs, colts = _colts_chiefs_pair()
    out = reconstruct_kalshi_spread_covers(
        [chiefs, colts], _spread_match_key, _spread_game_key)
    assert len(out) == 4
    lines = sorted((r.team, r.line) for r in out)
    assert lines == [("chiefs", -6.5), ("chiefs", 6.5), ("colts", -6.5), ("colts", 6.5)]


def test_favorite_own_side_is_unchanged_value_just_resigned():
    chiefs, colts = _colts_chiefs_pair()
    out = reconstruct_kalshi_spread_covers(
        [chiefs, colts], _spread_match_key, _spread_game_key)
    chiefs_neg = next(r for r in out if r.team == "chiefs" and r.line == -6.5)
    assert chiefs_neg.sides["cover"].ask == 0.52  # chiefs' own raw ask, untouched
    assert chiefs_neg.flags == []  # not a reconstruction - just re-signed


def test_underdog_true_cover_is_reconstructed_from_favorites_no_cover():
    chiefs, colts = _colts_chiefs_pair()
    out = reconstruct_kalshi_spread_covers(
        [chiefs, colts], _spread_match_key, _spread_game_key)
    colts_pos = next(r for r in out if r.team == "colts" and r.line == 6.5)
    # Colts' TRUE "+6.5 covers" price = Chiefs' own no_cover (0.48), NOT
    # Colts' own raw ask (0.14, a completely different proposition).
    assert colts_pos.sides["cover"].ask == 0.48
    assert colts_pos.sides["no_cover"].ask == 0.52
    assert any("reconstructed" in f for f in colts_pos.flags)


def test_reconstructed_ref_points_at_the_tradeable_counterpart_ticker():
    chiefs, colts = _colts_chiefs_pair()
    out = reconstruct_kalshi_spread_covers(
        [chiefs, colts], _spread_match_key, _spread_game_key)
    colts_pos = next(r for r in out if r.team == "colts" and r.line == 6.5)
    # you'd actually have to buy NO on Chiefs' own ticker to realize this
    # position - not Colts' own (wrong-proposition) ticker.
    assert colts_pos.sides["cover"].ref == "KXNFLSPREAD-26SEP20INDKC-KC7"


def test_match_keys_use_the_signed_line():
    chiefs, colts = _colts_chiefs_pair()
    out = reconstruct_kalshi_spread_covers(
        [chiefs, colts], _spread_match_key, _spread_game_key)
    colts_pos = next(r for r in out if r.team == "colts" and r.line == 6.5)
    assert colts_pos.match_key == "nflspread|2026-09-20|colts|6.5"
    chiefs_neg = next(r for r in out if r.team == "chiefs" and r.line == -6.5)
    assert chiefs_neg.match_key == "nflspread|2026-09-20|chiefs|-6.5"


def test_no_counterpart_at_that_line_is_dropped_not_guessed():
    # only ONE team has a ticker at this magnitude - can't reconstruct or
    # re-sign safely, must be dropped entirely.
    lone = _kalshi_spread("chiefs", "colts", "chiefs", 27.5, 0.07, 0.93,
                          "KXNFLSPREAD-26SEP20INDKC-KC28")
    out = reconstruct_kalshi_spread_covers(
        [lone], _spread_match_key, _spread_game_key)
    assert out == []


def test_multiple_lines_in_the_same_game_are_independent():
    chiefs65, colts65 = _colts_chiefs_pair(mag=6.5)
    chiefs35, colts35 = _colts_chiefs_pair(mag=3.5)
    out = reconstruct_kalshi_spread_covers(
        [chiefs65, colts65, chiefs35, colts35], _spread_match_key, _spread_game_key)
    assert len(out) == 8
    lines = {r.line for r in out}
    assert lines == {6.5, -6.5, 3.5, -3.5}


def test_does_not_mutate_the_input_records():
    chiefs, colts = _colts_chiefs_pair()
    orig_line, orig_ask = chiefs.line, chiefs.sides["cover"].ask
    reconstruct_kalshi_spread_covers([chiefs, colts], _spread_match_key, _spread_game_key)
    assert chiefs.line == orig_line
    assert chiefs.sides["cover"].ask == orig_ask


def test_real_live_numbers_reconstruct_close_to_sharp_consensus():
    # Regression pin for the actual incident: sharp consensus (Circa +
    # BetOnline) said Colts +6.5 was a genuine ~49.6% coinflip. Before
    # this fix, Colts' own raw ask (0.14) was compared directly against
    # that, a fake ~35 point "edge". The reconstructed price must land
    # close to the sharp number, not close to the wrong raw ask.
    chiefs, colts = _colts_chiefs_pair()
    out = reconstruct_kalshi_spread_covers(
        [chiefs, colts], _spread_match_key, _spread_game_key)
    colts_pos = next(r for r in out if r.team == "colts" and r.line == 6.5)
    sharp_fair = 0.4964
    assert abs(colts_pos.sides["cover"].ask - sharp_fair) < 0.02
    assert abs(colts_pos.sides["cover"].ask - 0.14) > 0.3  # nowhere near the wrong number
