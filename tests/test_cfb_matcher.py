"""CFB matcher tests — the CFB analogue of test_mlb_matcher.py."""

from datetime import date

from bot import config
from bot.cfb_ingest import (
    GameSide, NormalizedGame, TotalSide, NormalizedTotal,
    SpreadSide, NormalizedSpread, NormalizedTeamTotal, NormalizedOvertime,
)
from bot.cfb_matcher import (
    match_games, match_totals, match_spreads, match_team_totals,
    match_overtimes, game_flags,
)

_GOOD_KALSHI_RAW = {"markets": [
    {"rules_primary": "x", "rules_secondary": (
        "If the game is postponed but begins within 48 hours of its "
        "originally scheduled start time, the market will remain open and "
        "resolve based on the official final result. If the game is "
        "cancelled or not started within 48 hours of its originally "
        "scheduled start, the market will resolve to a fair price.")},
]}
_GOOD_POLY_RAW = {"moneyline": {"description": (
    "This market will settle to the winner of the X vs Y College Football "
    "game scheduled for Sep 12, 2026. If a tied final score is reported "
    "and no official winner is declared, this market will not resolve "
    "automatically. If the game is delayed, postponed, or suspended and "
    "not rescheduled to a date within two weeks of the originally "
    "scheduled date, the market will settle to the last fair market "
    "price. Outcome sourced from the relevant governing body.")}}


def make_game(away="wake forest", home="purdue", away_ask=0.45, home_ask=0.57,
             venue_away=None, venue_home=None, raw_k=None, raw_p=None):
    def side(team, ask):
        return GameSide(team=team, ref="ref", bid=ask - 0.02 if ask else None,
                        ask=ask, price_source="test")

    k = NormalizedGame(
        venue="kalshi", sport="cfb", game_date=date(2026, 9, 12),
        away=venue_away or away, home=venue_home or home,
        event_ref="k", sides={away: side(away, away_ask), home: side(home, home_ask)},
        match_key=f"cfbgame|2026-09-12|{away}-{home}", game_key="k",
        raw=raw_k or _GOOD_KALSHI_RAW)
    p = NormalizedGame(
        venue="polymarket_us", sport="cfb", game_date=date(2026, 9, 12),
        away=away, home=home, event_ref="p",
        sides={away: side(away, away_ask), home: side(home, home_ask)},
        match_key=f"cfbgame|2026-09-12|{away}-{home}", game_key="p",
        raw=raw_p or _GOOD_POLY_RAW)
    return k, p


def test_match_games_happy_path_no_flags():
    k, p = make_game()
    matched, rejects = match_games([k], [p])
    assert not rejects
    assert len(matched) == 1
    assert matched[0].flags == []
    assert matched[0].tradeable()


def test_match_games_rejects_team_set_mismatch():
    k, p = make_game()
    # Force different match_keys to land in the same key bucket manually
    p.away, p.home = "georgia", "ohio state"
    k.match_key = p.match_key
    matched, rejects = match_games([k], [p])
    assert not matched
    assert len(rejects) == 1
    assert "team sets differ" in rejects[0].reason


def test_match_games_flags_price_disagreement():
    k, p = make_game(away_ask=0.20, home_ask=0.82)
    p.sides[p.away].ask = 0.45
    p.sides[p.home].ask = 0.57
    matched, _ = match_games([k], [p])
    assert any("DISAGREEMENT" in f for f in matched[0].flags)
    assert not matched[0].tradeable()


def test_match_games_flags_resolution_drift():
    k, p = make_game(raw_k={"markets": [{"rules_primary": "x",
                                         "rules_secondary": "totally different template"}]})
    matched, _ = match_games([k], [p])
    assert any("postponement" in f.lower() for f in matched[0].flags)


def test_game_flags_is_reusable_standalone():
    """Same reasoning as MLB's game_flags(): must be callable again on
    live prices, not trusted only once at match time."""
    k, p = make_game()
    assert game_flags(k, p) == []
    p.sides[p.away].ask = 0.99
    assert any("DISAGREEMENT" in f for f in game_flags(k, p))


def make_total(line=57.5, over_ask=0.48, under_ask=0.53):
    def side(s, ask):
        return TotalSide(side=s, ref="ref", bid=ask - 0.02, ask=ask,
                         price_source="test")
    raw = {"market": {
        "rules_primary": "If the teams collectively score more than 57.5 "
                         "points in the X vs Y college football game "
                         "originally scheduled for Sep 12, 2026, then the "
                         "market resolves to Yes.",
        "rules_secondary": _GOOD_KALSHI_RAW["markets"][0]["rules_secondary"],
    }}
    poly_raw = {"market": {"description": (
        "This market will settle to Yes if X and Y combine for over 57.5 "
        "points in the X vs Y College Football game scheduled for Sep 12, "
        "2026. If the game is delayed, postponed, or suspended and not "
        "rescheduled to a date within two weeks of the originally "
        "scheduled date, the market will settle to the last fair market "
        "price.")}}
    k = NormalizedTotal(venue="kalshi", sport="cfb", game_date=date(2026, 9, 12),
                        away="wake forest", home="purdue", line=line,
                        event_ref="k", sides={"over": side("over", over_ask),
                                              "under": side("under", under_ask)},
                        match_key=f"cfbtotal|2026-09-12|purdue-wake forest|{line}",
                        game_key="k", raw=raw)
    p = NormalizedTotal(venue="polymarket_us", sport="cfb", game_date=date(2026, 9, 12),
                        away="wake forest", home="purdue", line=line,
                        event_ref="p", sides={"over": side("over", over_ask),
                                              "under": side("under", under_ask)},
                        match_key=k.match_key, game_key="p", raw=poly_raw)
    return k, p


def test_match_totals_happy_path():
    k, p = make_total()
    matched, rejects = match_totals([k], [p])
    assert not rejects
    assert matched[0].flags == []


def test_match_totals_different_lines_never_match():
    k, _ = make_total(line=57.5)
    _, p = make_total(line=48.5)
    matched, rejects = match_totals([k], [p])
    assert not matched  # different match_keys -> simply unmatched, not rejected
    assert not rejects


def make_spread(team="purdue", line=7.5, cover_ask=0.62, no_cover_ask=0.42):
    def side(s, ask):
        return SpreadSide(side=s, ref="ref", bid=ask - 0.02, ask=ask,
                          price_source="test")
    raw = {"market": {
        "rules_primary": f"If Purdue wins by more than {line} points in "
                         f"the Wake Forest vs Purdue college football game "
                         f"originally scheduled for Sep 12, 2026, then the "
                         f"market resolves to Yes.",
        "rules_secondary": _GOOD_KALSHI_RAW["markets"][0]["rules_secondary"],
    }}
    poly_raw = {"market": {"description": (
        f"This market will settle to Yes if Boilermakers covers a "
        f"-{line} point spread in the Boilermakers vs Demon Deacons College "
        f"Football game scheduled for Sep 12, 2026. If the game is "
        f"delayed, postponed, or suspended and not rescheduled to a date "
        f"within two weeks of the originally scheduled date, the market "
        f"will settle to the last fair market price.")}}
    k = NormalizedSpread(venue="kalshi", sport="cfb", game_date=date(2026, 9, 12),
                         away="wake forest", home="purdue", team=team, line=line,
                         event_ref="k", sides={"cover": side("cover", cover_ask),
                                               "no_cover": side("no_cover", no_cover_ask)},
                         match_key=f"cfbspread|2026-09-12|{team}|{line}",
                         game_key="k", raw=raw)
    p = NormalizedSpread(venue="polymarket_us", sport="cfb", game_date=date(2026, 9, 12),
                         away="wake forest", home="purdue", team=team, line=line,
                         event_ref="p", sides={"cover": side("cover", cover_ask),
                                               "no_cover": side("no_cover", no_cover_ask)},
                         match_key=k.match_key, game_key="p", raw=poly_raw,
                         cover_is_long=False)
    return k, p


def test_match_spreads_happy_path():
    k, p = make_spread()
    matched, rejects = match_spreads([k], [p])
    assert not rejects
    assert matched[0].flags == []
    assert matched[0].team == "purdue"


def test_match_spreads_different_teams_same_line_never_match():
    k, _ = make_spread(team="purdue")
    _, p = make_spread(team="wake forest")
    matched, rejects = match_spreads([k], [p])
    assert not matched
    assert not rejects


def make_team_total(team="purdue", line=17.5, yes_ask=0.47, no_ask=0.55):
    def side(s, ask):
        return SpreadSide(side=s, ref="ref", bid=ask - 0.02, ask=ask,
                          price_source="test")
    raw = {"market": {
        "rules_primary": f"If Purdue scores over {line} points in the "
                         f"Wake Forest vs Purdue college football game "
                         f"originally scheduled for Sep 12, 2026, then the "
                         f"market resolves to Yes.",
        "rules_secondary": _GOOD_KALSHI_RAW["markets"][0]["rules_secondary"],
    }}
    poly_raw = {"market": {"description": (
        f"Team Point Total settles Over if Purdue scores more than "
        f"{line} points in the full game of Wake Forest vs Purdue College "
        f"Football game scheduled for Sep 12, 2026. If the game is "
        f"delayed, postponed, or suspended before this market is "
        f"determined and is not resumed or rescheduled within two weeks "
        f"of the originally scheduled date, it will be flagged for manual "
        f"last-fair-market-price settlement.")}}
    k = NormalizedTeamTotal(venue="kalshi", sport="cfb", game_date=date(2026, 9, 12),
                            away="wake forest", home="purdue", team=team, line=line,
                            event_ref="k", sides={"yes": side("yes", yes_ask),
                                                  "no": side("no", no_ask)},
                            match_key=f"cfbteamtotal|2026-09-12|{team}|{line}",
                            game_key="k", raw=raw)
    p = NormalizedTeamTotal(venue="polymarket_us", sport="cfb", game_date=date(2026, 9, 12),
                            away="wake forest", home="purdue", team=team, line=line,
                            event_ref="p", sides={"yes": side("yes", yes_ask),
                                                  "no": side("no", no_ask)},
                            match_key=k.match_key, game_key="p", raw=poly_raw)
    return k, p


def test_match_team_totals_happy_path():
    k, p = make_team_total()
    matched, rejects = match_team_totals([k], [p])
    assert not rejects
    assert matched[0].flags == []


def make_overtime(line=0.5, yes_ask=0.12, no_ask=0.90):
    def side(s, ask):
        return SpreadSide(side=s, ref="ref", bid=ask - 0.02, ask=ask,
                          price_source="test")
    raw = {"market": {
        "rules_primary": "If at least 1 overtime period is played in the "
                        "Wake Forest vs Purdue college football game "
                        "originally scheduled for Sep 12, 2026, then the "
                        "market resolves to Yes.",
        "rules_secondary": _GOOD_KALSHI_RAW["markets"][0]["rules_secondary"],
    }}
    poly_raw = {"market": {"description": (
        "Overtime? settles Yes if overtime is played in the Wake Forest "
        "vs Purdue College Football game scheduled for Sep 12, 2026. If "
        "the game is delayed, postponed, or suspended before this market "
        "is determined and is not resumed or rescheduled within two days "
        "of the originally scheduled date, it will be flagged for manual "
        "last-fair-market-price settlement.")}}
    k = NormalizedOvertime(venue="kalshi", sport="cfb", game_date=date(2026, 9, 12),
                           away="wake forest", home="purdue", line=line,
                           event_ref="k", sides={"yes": side("yes", yes_ask),
                                                 "no": side("no", no_ask)},
                           match_key=f"cfbot|2026-09-12|purdue-wake forest|{line}",
                           game_key="k", raw=raw)
    p = NormalizedOvertime(venue="polymarket_us", sport="cfb", game_date=date(2026, 9, 12),
                           away="wake forest", home="purdue", line=line,
                           event_ref="p", sides={"yes": side("yes", yes_ask),
                                                 "no": side("no", no_ask)},
                           match_key=k.match_key, game_key="p", raw=poly_raw)
    return k, p


def test_match_overtimes_happy_path():
    k, p = make_overtime()
    matched, rejects = match_overtimes([k], [p])
    assert not rejects
    assert matched[0].flags == []


def test_match_overtimes_wrong_line_never_matches_pm_single_line():
    k, _ = make_overtime(line=1.5)  # Kalshi's ">= 2" rung
    _, p = make_overtime(line=0.5)  # Polymarket US only lists this one
    matched, rejects = match_overtimes([k], [p])
    assert not matched
    assert not rejects
