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


# --------------------------------------------------------------------------
# Polymarket US spreads - sign_polymarket_spreads() (added 2026-10-21)
# --------------------------------------------------------------------------

from bot import ev_executor, ev_matcher  # noqa: E402
from bot.ev_spread_reconstruct import sign_polymarket_spreads  # noqa: E402
from bot.sharp_ingest import NormalizedSharpSpread, SharpQuote  # noqa: E402


def _pm_spread(team, line=6.5, cover_ask=0.53, no_cover_ask=0.49, cover_is_long=True):
    """Polymarket record in the unsigned "<team> wins by more than <line>" shape."""
    cover_src, no_src = (("pmus_long_quote", "pmus_short_quote") if cover_is_long
                         else ("pmus_short_quote", "pmus_long_quote"))
    sides = {"cover": SpreadSide("cover", "pm-slug", None, cover_ask, cover_src),
             "no_cover": SpreadSide("no_cover", "pm-slug", None, no_cover_ask, no_src)}
    d = date(2026, 9, 20)
    return NormalizedSpread(
        venue="polymarket_us", sport="nfl", game_date=d, away="colts", home="chiefs",
        team=team, line=line, event_ref="pm-slug", sides=sides,
        match_key=_spread_match_key(d, team, line),
        game_key=_spread_game_key(d, "colts", "chiefs", team, line), cover_is_long=cover_is_long)


def _sharp(team, line, p_cover):
    d = date(2026, 9, 20)
    return NormalizedSharpSpread(
        sport="nfl", game_date=d, away="colts", home="chiefs", team=team, line=line, event_ref="x",
        sides={"cover": SharpQuote("cover", p_cover, 1, {"pinnacle": p_cover}),
               "no_cover": SharpQuote("no_cover", 1 - p_cover, 1, {"pinnacle": 1 - p_cover})},
        match_key=_spread_match_key(d, team, line), game_key="x")


def test_pm_favorite_becomes_minus_line_with_same_prices():
    out = sign_polymarket_spreads([_pm_spread("chiefs")], _spread_match_key, _spread_game_key)
    fav = next(r for r in out if r.team == "chiefs")
    assert fav.line == -6.5 and fav.match_key.endswith("|chiefs|-6.5")
    assert fav.sides["cover"].ask == 0.53 and fav.cover_is_long is True


def test_pm_other_team_becomes_plus_line_with_sides_swapped():
    out = sign_polymarket_spreads([_pm_spread("chiefs")], _spread_match_key, _spread_game_key)
    dog = next(r for r in out if r.team == "colts")
    # "Colts +6.5 covers" == NOT "Chiefs win by more than 6.5"
    assert dog.line == 6.5 and dog.match_key.endswith("|colts|6.5")
    assert dog.sides["cover"].ask == 0.49 and dog.sides["no_cover"].ask == 0.53
    assert dog.sides["cover"].side == "cover" and dog.cover_is_long is False


def test_pm_unsigned_dog_record_never_matches_sharp_plus_line_unconverted():
    """The bug this fixes: raw 'colts|6.5' (Colts win by MORE than 6.5) used
    to match sharp's 'colts|6.5' (Colts +6.5 covers) - different bets."""
    raw = _pm_spread("colts", cover_ask=0.14, no_cover_ask=0.88, cover_is_long=True)
    out = sign_polymarket_spreads([raw], _spread_match_key, _spread_game_key)
    assert {(r.team, r.line) for r in out} == {("colts", -6.5), ("chiefs", 6.5)}
    matched, _ = ev_matcher.match_against_sharp(out, [_sharp("colts", 6.5, 0.50)],
                                                "polymarket_us", "nfl", "spread")
    assert matched == []


def test_pm_signed_records_buy_the_right_physical_side():
    out = sign_polymarket_spreads([_pm_spread("chiefs", cover_is_long=True)],
                                  _spread_match_key, _spread_game_key)
    for r in out:
        m = ev_matcher.MatchedVsSharp(r.match_key, r.game_date, r.away, r.home, "polymarket_us",
                                      "nfl", "spread", r, _sharp(r.team, r.line, 0.5))
        # the physical side bought must be the one whose price we quoted
        for outcome, side in r.sides.items():
            phys = ev_executor._polymarket_side_for_outcome(m, outcome) \
                if hasattr(ev_executor, "_polymarket_side_for_outcome") else None
            if phys is not None:
                assert side.price_source == f"pmus_{phys}_quote"


def test_pm_sign_does_not_mutate_input():
    raw = _pm_spread("chiefs")
    sign_polymarket_spreads([raw], _spread_match_key, _spread_game_key)
    assert raw.line == 6.5 and raw.sides["cover"].ask == 0.53
