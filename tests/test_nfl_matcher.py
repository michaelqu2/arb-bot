"""NFL matcher tests — the NFL analogue of test_cfb_matcher.py."""

from datetime import date

from bot.nfl_ingest import (
    GameSide, NormalizedGame, TotalSide, NormalizedTotal,
    SpreadSide, NormalizedSpread, NormalizedTeamTotal, NormalizedOvertime,
    NormalizedFirstHalfWinner, NormalizedFirstHalfSpread,
    NormalizedFirstHalfTeamTotal, NormalizedFirstHalfTotal, FIRST_HALF_TIE,
)
from bot.nfl_matcher import (
    match_games, match_totals, match_spreads, match_team_totals,
    match_overtimes, game_flags,
    match_first_half_winners, match_first_half_spreads,
    match_first_half_team_totals, match_first_half_totals,
)

_GOOD_KALSHI_RAW = {"markets": [
    {"rules_primary": "x", "rules_secondary": (
        "If the game is postponed but begins within 48 hours from its "
        "originally scheduled start time, the market will remain open and "
        "resolve based on the official final result. If the game ends in "
        "a tie, the market will resolve to $0.50 for each team. If the "
        "game is not started within 48 hours, the market will resolve to "
        "a fair price.")},
]}
_GOOD_POLY_RAW = {"moneyline": {"description": (
    "This market will settle to the winner of the X vs Y professional "
    "football game scheduled for Sep 13, 2026. If the game ends in a "
    "tie, the market will settle to $0.50. If the game is delayed, "
    "postponed, or suspended and not rescheduled to a date within two "
    "weeks of the originally scheduled date, the market will settle to "
    "the last fair market price. Outcome sourced from the relevant "
    "governing body.")}}


def make_game(away="bears", home="panthers", away_ask=0.45, home_ask=0.57,
             raw_k=None, raw_p=None):
    def side(team, ask):
        return GameSide(team=team, ref="ref", bid=ask - 0.02 if ask else None,
                        ask=ask, price_source="test")

    k = NormalizedGame(
        venue="kalshi", sport="nfl", game_date=date(2026, 9, 13),
        away=away, home=home, event_ref="k",
        sides={away: side(away, away_ask), home: side(home, home_ask)},
        match_key=f"nflgame|2026-09-13|{away}-{home}", game_key="k",
        raw=raw_k or _GOOD_KALSHI_RAW)
    p = NormalizedGame(
        venue="polymarket_us", sport="nfl", game_date=date(2026, 9, 13),
        away=away, home=home, event_ref="p",
        sides={away: side(away, away_ask), home: side(home, home_ask)},
        match_key=f"nflgame|2026-09-13|{away}-{home}", game_key="p",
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
    p.away, p.home = "cowboys", "eagles"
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


def test_match_games_flags_resolution_drift_when_tie_clause_missing():
    # NFL-specific: the tie-handling clause must be checked, not just the
    # postponement one.
    bad_raw = {"markets": [{"rules_primary": "x", "rules_secondary": (
        "If the game is postponed but begins within 48 hours from its "
        "originally scheduled start time, the market will remain open. "
        "If the game is not started within 48 hours, the market will "
        "resolve to a fair price.")}]}
    k, p = make_game(raw_k=bad_raw)
    matched, _ = match_games([k], [p])
    assert any("tie" in f.lower() or "postponement" in f.lower()
              for f in matched[0].flags)


def test_game_flags_is_reusable_standalone():
    k, p = make_game()
    assert game_flags(k, p) == []
    p.sides[p.away].ask = 0.99
    assert any("DISAGREEMENT" in f for f in game_flags(k, p))


def make_total(line=57.5, over_ask=0.48, under_ask=0.53):
    def side(s, ask):
        return TotalSide(side=s, ref="ref", bid=ask - 0.02, ask=ask,
                         price_source="test")
    raw = {"market": {
        "rules_primary": "If Chicago and Carolina collectively score more "
                         "than 57.5 points in the Chicago vs Carolina Pro "
                         "Football game originally scheduled for Sep 13, "
                         "2026, then the market resolves to Yes.",
        "rules_secondary": _GOOD_KALSHI_RAW["markets"][0]["rules_secondary"],
    }}
    poly_raw = {"market": {"description": (
        "This market will settle to Yes if X and Y combine for over 57.5 "
        "points in the X vs Y professional football game scheduled for "
        "Sep 13, 2026. If the game is delayed, postponed, or suspended "
        "and not rescheduled to a date within two weeks of the originally "
        "scheduled date, the market will settle to the last fair market "
        "price.")}}
    k = NormalizedTotal(venue="kalshi", sport="nfl", game_date=date(2026, 9, 13),
                        away="bears", home="panthers", line=line,
                        event_ref="k", sides={"over": side("over", over_ask),
                                              "under": side("under", under_ask)},
                        match_key=f"nfltotal|2026-09-13|bears-panthers|{line}",
                        game_key="k", raw=raw)
    p = NormalizedTotal(venue="polymarket_us", sport="nfl", game_date=date(2026, 9, 13),
                        away="bears", home="panthers", line=line,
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
    assert not matched
    assert not rejects


def make_spread(team="panthers", line=16.5, cover_ask=0.62, no_cover_ask=0.42):
    def side(s, ask):
        return SpreadSide(side=s, ref="ref", bid=ask - 0.02, ask=ask,
                          price_source="test")
    raw = {"market": {
        "rules_primary": f"If Carolina wins by more than {line} points in "
                         f"the Chicago vs Carolina Pro Football game "
                         f"originally scheduled for Sep 13, 2026, then the "
                         f"market resolves to Yes.",
        "rules_secondary": _GOOD_KALSHI_RAW["markets"][0]["rules_secondary"],
    }}
    poly_raw = {"market": {"description": (
        f"This market will settle to Yes if Carolina Panthers covers a "
        f"-{line} point spread in the Carolina Panthers vs Chicago Bears "
        f"professional football game scheduled for Sep 13, 2026. If the "
        f"game is delayed, postponed, or suspended and not rescheduled "
        f"to a date within two weeks of the originally scheduled date, "
        f"the market will settle to the last fair market price.")}}
    k = NormalizedSpread(venue="kalshi", sport="nfl", game_date=date(2026, 9, 13),
                         away="bears", home="panthers", team=team, line=line,
                         event_ref="k", sides={"cover": side("cover", cover_ask),
                                               "no_cover": side("no_cover", no_cover_ask)},
                         match_key=f"nflspread|2026-09-13|{team}|{line}",
                         game_key="k", raw=raw)
    p = NormalizedSpread(venue="polymarket_us", sport="nfl", game_date=date(2026, 9, 13),
                         away="bears", home="panthers", team=team, line=line,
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
    assert matched[0].team == "panthers"


def test_match_spreads_different_teams_same_line_never_match():
    k, _ = make_spread(team="panthers")
    _, p = make_spread(team="bears")
    matched, rejects = match_spreads([k], [p])
    assert not matched
    assert not rejects


def make_team_total(team="panthers", line=17.5, yes_ask=0.47, no_ask=0.55):
    def side(s, ask):
        return SpreadSide(side=s, ref="ref", bid=ask - 0.02, ask=ask,
                          price_source="test")
    raw = {"market": {
        "rules_primary": f"If Carolina scores over {line} points in the "
                         f"Chicago vs Carolina Pro Football game "
                         f"originally scheduled for Sep 13, 2026, then the "
                         f"market resolves to Yes.",
        "rules_secondary": _GOOD_KALSHI_RAW["markets"][0]["rules_secondary"],
    }}
    poly_raw = {"market": {"description": (
        f"Team Point Total settles Over if Carolina Panthers scores "
        f"more than {line} points in the full game of the Chicago Bears vs Carolina Panthers "
        f"professional football game scheduled for Sep 13, 2026. If the "
        f"game is delayed, postponed, or suspended and not rescheduled "
        f"to a date within two weeks of the originally scheduled date, "
        f"the market will settle to the last fair market price.")}}
    k = NormalizedTeamTotal(venue="kalshi", sport="nfl", game_date=date(2026, 9, 13),
                            away="bears", home="panthers", team=team, line=line,
                            event_ref="k", sides={"yes": side("yes", yes_ask),
                                                  "no": side("no", no_ask)},
                            match_key=f"nflteamtotal|2026-09-13|{team}|{line}",
                            game_key="k", raw=raw)
    p = NormalizedTeamTotal(venue="polymarket_us", sport="nfl", game_date=date(2026, 9, 13),
                            away="bears", home="panthers", team=team, line=line,
                            event_ref="p", sides={"yes": side("yes", yes_ask),
                                                  "no": side("no", no_ask)},
                            match_key=k.match_key, game_key="p", raw=poly_raw)
    return k, p


def test_match_team_totals_happy_path():
    k, p = make_team_total()
    matched, rejects = match_team_totals([k], [p])
    assert not rejects
    assert matched[0].flags == []


def make_overtime(yes_ask=0.12, no_ask=0.90):
    def side(s, ask):
        return SpreadSide(side=s, ref="ref", bid=ask - 0.02, ask=ask,
                          price_source="test")
    raw = {"market": {
        "rules_primary": "If the Chicago vs Carolina Pro Football game "
                        "originally scheduled for Sep 13, 2026 goes to "
                        "overtime, then the market resolves to Yes.",
        "rules_secondary": _GOOD_KALSHI_RAW["markets"][0]["rules_secondary"],
    }}
    poly_raw = {"market": {"description": (
        "This market settles Yes if overtime is played in the "
        "Chicago Bears vs Carolina Panthers professional football game "
        "scheduled for Sep 13, 2026. If the game is delayed, postponed, "
        "or suspended and not rescheduled to a date within two days of "
        "the originally scheduled date, the market will settle to the "
        "last fair market price.")}}
    k = NormalizedOvertime(venue="kalshi", sport="nfl", game_date=date(2026, 9, 13),
                           away="bears", home="panthers",
                           event_ref="k", sides={"yes": side("yes", yes_ask),
                                                 "no": side("no", no_ask)},
                           match_key="nflot|2026-09-13|bears-panthers",
                           game_key="k", raw=raw)
    p = NormalizedOvertime(venue="polymarket_us", sport="nfl", game_date=date(2026, 9, 13),
                           away="bears", home="panthers",
                           event_ref="p", sides={"yes": side("yes", yes_ask),
                                                 "no": side("no", no_ask)},
                           match_key=k.match_key, game_key="p", raw=poly_raw)
    return k, p


def test_match_overtimes_happy_path():
    k, p = make_overtime()
    matched, rejects = match_overtimes([k], [p])
    assert not rejects
    assert matched[0].flags == []
    assert not hasattr(matched[0], "line")


def test_match_overtimes_different_team_pair_never_matches():
    k, _ = make_overtime()
    p2, _ = make_overtime()
    p2.away, p2.home = "cowboys", "eagles"
    p2.match_key = "nflot|2026-09-13|cowboys-eagles"
    matched, rejects = match_overtimes([k], [p2])
    assert not matched
    assert not rejects


# --------------------------------------------------------------------------
# 1st Half — a fourth NFL market WINDOW (the NFL analogue of MLB's F5).
# --------------------------------------------------------------------------

_GOOD_1H_WINNER_SECONDARY = (
    "The following market refers to the team that scores the most points "
    "during the 1st Half. Only points scored during the 1st Half of play "
    "count towards this market. If both teams score the same amount of "
    "points during the half, all team strikes resolve to No and the Tie "
    "strike resolves to Yes.")


def make_1h_winner(outcome="panthers", yes_ask=0.45, no_ask=0.56):
    def side(s, ask):
        return SpreadSide(side=s, ref="ref", bid=ask - 0.02, ask=ask,
                          price_source="test")
    yes_clause = "neither team" if outcome == FIRST_HALF_TIE else "Carolina"
    raw = {"market": {
        "rules_primary": f"If {yes_clause} wins the 1st Half of the "
                         f"Chicago vs Carolina Pro Football game originally "
                         f"scheduled for Sep 13, 2026, then the market "
                         f"resolves to Yes.",
        "rules_secondary": _GOOD_1H_WINNER_SECONDARY,
    }}
    poly_raw = {"market": {"description": (
        "This market will settle to the team that scores more points in the first half of the "
        "Chicago Bears vs Carolina Panthers professional football game "
        "scheduled for Sep 13, 2026. If both teams score the same number "
        "of points in the first half, the market will settle to Tie. If "
        "the game is delayed, postponed, or suspended and not rescheduled "
        "to a date within two weeks of the originally scheduled date, the "
        "market will settle to the last fair market price.")}}
    k = NormalizedFirstHalfWinner(
        venue="kalshi", sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", outcome=outcome,
        event_ref="k", sides={"yes": side("yes", yes_ask), "no": side("no", no_ask)},
        match_key=f"nfl1hwin|2026-09-13|bears-panthers|{outcome}",
        game_key="k", raw=raw)
    p = NormalizedFirstHalfWinner(
        venue="polymarket_us", sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", outcome=outcome,
        event_ref="p", sides={"yes": side("yes", yes_ask), "no": side("no", no_ask)},
        match_key=k.match_key, game_key="p", raw=poly_raw)
    return k, p


def test_match_first_half_winners_happy_path_team():
    k, p = make_1h_winner(outcome="panthers")
    matched, rejects = match_first_half_winners([k], [p])
    assert not rejects
    assert matched[0].flags == []
    assert matched[0].outcome == "panthers"


def test_match_first_half_winners_happy_path_tie():
    k, p = make_1h_winner(outcome=FIRST_HALF_TIE)
    matched, rejects = match_first_half_winners([k], [p])
    assert not rejects
    assert matched[0].flags == []
    assert matched[0].outcome == FIRST_HALF_TIE


def test_first_half_winner_team_and_tie_never_collide():
    # same team pair and date, but different outcomes - must never match
    # against each other even if a bug made their match_keys collide.
    k_team, _ = make_1h_winner(outcome="panthers")
    _, p_tie = make_1h_winner(outcome=FIRST_HALF_TIE)
    p_tie.match_key = k_team.match_key  # force a collision to prove the reject fires
    matched, rejects = match_first_half_winners([k_team], [p_tie])
    assert not matched
    assert len(rejects) == 1
    assert "differ" in rejects[0].reason


def make_1h_spread(team="panthers", line=6.5, cover_ask=0.49, no_cover_ask=0.54):
    def side(s, ask):
        return SpreadSide(side=s, ref="ref", bid=ask - 0.02, ask=ask,
                          price_source="test")
    raw = {"market": {
        "rules_primary": f"If Carolina wins by more than {line} points in "
                         f"the 1st half of the Chicago vs Carolina Pro "
                         f"Football game originally scheduled for Sep 13, "
                         f"2026, then the market resolves to Yes.",
        "rules_secondary": "generic disclaimer only",
    }}
    poly_raw = {"market": {"description": (
        f"This market will settle to Yes if Carolina Panthers covers a "
        f"-{line} point spread in the first half of "
        f"the Chicago Bears vs Carolina Panthers professional football "
        f"game scheduled for Sep 13, 2026. If the game is delayed, "
        f"postponed, or suspended and not rescheduled to a date within "
        f"two weeks of the originally scheduled date, the market will "
        f"settle to the last fair market price.")}}
    k = NormalizedFirstHalfSpread(
        venue="kalshi", sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", team=team, line=line,
        event_ref="k", sides={"cover": side("cover", cover_ask),
                              "no_cover": side("no_cover", no_cover_ask)},
        match_key=f"nfl1hspread|2026-09-13|{team}|{line}",
        game_key="k", raw=raw)
    p = NormalizedFirstHalfSpread(
        venue="polymarket_us", sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", team=team, line=line,
        event_ref="p", sides={"cover": side("cover", cover_ask),
                              "no_cover": side("no_cover", no_cover_ask)},
        match_key=k.match_key, game_key="p", raw=poly_raw, cover_is_long=False)
    return k, p


def test_match_first_half_spreads_happy_path():
    k, p = make_1h_spread()
    matched, rejects = match_first_half_spreads([k], [p])
    assert not rejects
    assert matched[0].flags == []
    assert matched[0].team == "panthers"


def test_match_first_half_spreads_different_teams_same_line_never_match():
    k, _ = make_1h_spread(team="panthers")
    _, p = make_1h_spread(team="bears")
    matched, rejects = match_first_half_spreads([k], [p])
    assert not matched
    assert not rejects


def make_1h_team_total(team="panthers", line=10.5, yes_ask=0.50, no_ask=0.53):
    def side(s, ask):
        return SpreadSide(side=s, ref="ref", bid=ask - 0.02, ask=ask,
                          price_source="test")
    raw = {"market": {
        "rules_primary": f"If Carolina scores over {line} points in the "
                         f"1st half of the Chicago vs Carolina Pro Football "
                         f"game originally scheduled for Sep 13, 2026, "
                         f"then the market resolves to Yes.",
        "rules_secondary": "generic disclaimer only",
    }}
    poly_raw = {"market": {"description": (
        f"Team 1st Half Point Total settles Over if Carolina Panthers scores more than "
        f"{line} points in the first half of the Chicago Bears vs Carolina "
        f"Panthers professional football game scheduled for Sep 13, 2026. "
        f"If the game is delayed, postponed, or suspended and not "
        f"rescheduled to a date within two weeks of the originally "
        f"scheduled date, the market will settle to the last fair market "
        f"price.")}}
    k = NormalizedFirstHalfTeamTotal(
        venue="kalshi", sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", team=team, line=line,
        event_ref="k", sides={"yes": side("yes", yes_ask), "no": side("no", no_ask)},
        match_key=f"nfl1hteamtotal|2026-09-13|{team}|{line}",
        game_key="k", raw=raw)
    p = NormalizedFirstHalfTeamTotal(
        venue="polymarket_us", sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", team=team, line=line,
        event_ref="p", sides={"yes": side("yes", yes_ask), "no": side("no", no_ask)},
        match_key=k.match_key, game_key="p", raw=poly_raw)
    return k, p


def test_match_first_half_team_totals_happy_path():
    k, p = make_1h_team_total()
    matched, rejects = match_first_half_team_totals([k], [p])
    assert not rejects
    assert matched[0].flags == []


def make_1h_total(line=16.5, over_ask=0.48, under_ask=0.55):
    def side(s, ask):
        return TotalSide(side=s, ref="ref", bid=ask - 0.02, ask=ask,
                         price_source="test")
    raw = {"market": {
        "rules_primary": f"If Chicago and Carolina collectively score more "
                         f"than {line} points in the 1st half of the "
                         f"Chicago vs Carolina Pro Football game originally "
                         f"scheduled for Sep 13, 2026, then the market "
                         f"resolves to Yes.",
        "rules_secondary": "generic disclaimer only",
    }}
    poly_raw = {"market": {"description": (
        f"This market will settle to Yes if Chicago Bears and Carolina "
        f"Panthers combine for over {line} points in the first half of "
        f"the Chicago Bears vs Carolina Panthers professional football "
        f"game scheduled for Sep 13, 2026. If the game is delayed, "
        f"postponed, or suspended and not rescheduled to a date within "
        f"two weeks of the originally scheduled date, the market will "
        f"settle to the last fair market price.")}}
    k = NormalizedFirstHalfTotal(
        venue="kalshi", sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", line=line,
        event_ref="k", sides={"over": side("over", over_ask),
                              "under": side("under", under_ask)},
        match_key=f"nfl1htotal|2026-09-13|bears-panthers|{line}",
        game_key="k", raw=raw)
    p = NormalizedFirstHalfTotal(
        venue="polymarket_us", sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", line=line,
        event_ref="p", sides={"over": side("over", over_ask),
                              "under": side("under", under_ask)},
        match_key=k.match_key, game_key="p", raw=poly_raw)
    return k, p


def test_match_first_half_totals_happy_path():
    k, p = make_1h_total()
    matched, rejects = match_first_half_totals([k], [p])
    assert not rejects
    assert matched[0].flags == []
    assert matched[0].line == 16.5


def test_match_first_half_totals_different_lines_never_match():
    k, _ = make_1h_total(line=16.5)
    _, p = make_1h_total(line=17.5)
    matched, rejects = match_first_half_totals([k], [p])
    assert not matched
    assert not rejects
