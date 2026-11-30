"""
Adversarial tests for bot/sharp_ingest.py. Plain pytest functions with
`_`-prefixed factory helpers building raw event dicts shaped like real
SportsGameOdds API responses (see bot/sharp_odds_client.py's docstring
for what's confirmed live), matching this repo's existing style (e.g.
test_nfl_ingest.py).

Covers the real bug found running this against live data before any test
existed: a book quoting a DIFFERENT line for one side of a spread (e.g.
home +7.5 vs away -7.5, opposite signs) was being checked against a
single shared reference line, silently zeroing out every book on one
side and rejecting 100% of real spread markets. See
test_spread_uses_the_correct_per_side_reference_line below.
"""

import pytest

from bot.sharp_ingest import (
    MONEYLINE_BOOK_WEIGHTS,
    _consensus,
    normalize_sharp_moneyline,
    normalize_sharp_spreads,
    normalize_sharp_team_totals,
    normalize_sharp_total,
)

BOOKS = ("draftkings", "fanduel")


def _quote(odds, **extra):
    entry = {"odds": odds}
    entry.update(extra)
    return entry


def _event(away_name="New York Jets", home_name="Tennessee Titans",
           starts_at="2026-09-13T17:00:00.000Z",
           home_ml=-110, away_ml=-110,
           home_spread_line=-3.5, home_spread_odds=-110,
           away_spread_line=3.5, away_spread_odds=-110,
           total_line=44.5, over_odds=-110, under_odds=-110,
           away_team_total_line=21.5, home_team_total_line=28.5,
           away_tt_over_odds=-110, away_tt_under_odds=-110,
           home_tt_over_odds=-110, home_tt_under_odds=-110,
           books=BOOKS, include_ml=True, include_spread=True, include_total=True,
           include_team_total=False, spread_book_overrides=None):
    odds = {}
    spread_book_overrides = spread_book_overrides or {}
    if include_ml:
        odds["points-home-game-ml-home"] = {
            "byBookmaker": {b: _quote(home_ml) for b in books}}
        odds["points-away-game-ml-away"] = {
            "byBookmaker": {b: _quote(away_ml) for b in books}}
    if include_spread:
        home_bb = {}
        away_bb = {}
        for b in books:
            hl = spread_book_overrides.get(("home", b), home_spread_line)
            al = spread_book_overrides.get(("away", b), away_spread_line)
            home_bb[b] = _quote(home_spread_odds, spread=str(hl))
            away_bb[b] = _quote(away_spread_odds, spread=str(al))
        odds["points-home-game-sp-home"] = {"bookSpread": str(home_spread_line),
                                            "byBookmaker": home_bb}
        odds["points-away-game-sp-away"] = {"bookSpread": str(away_spread_line),
                                            "byBookmaker": away_bb}
    if include_total:
        odds["points-all-game-ou-over"] = {
            "bookOverUnder": str(total_line),
            "byBookmaker": {b: _quote(over_odds, overUnder=str(total_line)) for b in books}}
        odds["points-all-game-ou-under"] = {
            "bookOverUnder": str(total_line),
            "byBookmaker": {b: _quote(under_odds, overUnder=str(total_line)) for b in books}}
    if include_team_total:
        odds["points-away-game-ou-over"] = {
            "bookOverUnder": str(away_team_total_line),
            "byBookmaker": {b: _quote(away_tt_over_odds, overUnder=str(away_team_total_line))
                           for b in books}}
        odds["points-away-game-ou-under"] = {
            "bookOverUnder": str(away_team_total_line),
            "byBookmaker": {b: _quote(away_tt_under_odds, overUnder=str(away_team_total_line))
                           for b in books}}
        odds["points-home-game-ou-over"] = {
            "bookOverUnder": str(home_team_total_line),
            "byBookmaker": {b: _quote(home_tt_over_odds, overUnder=str(home_team_total_line))
                           for b in books}}
        odds["points-home-game-ou-under"] = {
            "bookOverUnder": str(home_team_total_line),
            "byBookmaker": {b: _quote(home_tt_under_odds, overUnder=str(home_team_total_line))
                           for b in books}}

    return {
        "eventID": "evt1",
        "status": {"startsAt": starts_at},
        "teams": {
            "away": {"names": {"long": away_name}},
            "home": {"names": {"long": home_name}},
        },
        "odds": odds,
    }


# --- moneyline -------------------------------------------------------------


# --- weighted consensus (_consensus()), added 2026-09-19 (Michael:
# "determine which sharp book and how much weight should be for each
# events") - empirically derived from a real book_backtest run, see
# MONEYLINE_BOOK_WEIGHTS's own comment for the numbers. -----------------


def test_consensus_unweighted_is_a_plain_mean():
    quotes = _consensus(
        {"home": {"byBookmaker": {"a": {"odds": -110}, "b": {"odds": 110}}},
         "away": {"byBookmaker": {"a": {"odds": -110}, "b": {"odds": -130}}}},
        books=("a", "b"))
    assert quotes is not None
    # unweighted mean of the two books' de-vigged home probabilities
    from bot.devig import devig_market
    fair_a = devig_market({"home": -110, "away": -110})
    fair_b = devig_market({"home": 110, "away": -130})
    expected = (fair_a["home"] + fair_b["home"]) / 2
    assert quotes["home"].fair_prob == pytest.approx(expected)


def test_consensus_weighted_pulls_toward_the_higher_weight_book():
    from bot.devig import devig_market
    fair_a = devig_market({"home": -200, "away": 170})  # book "a": home heavily favored
    fair_b = devig_market({"home": 105, "away": -125})  # book "b": near coinflip
    quotes_unweighted = _consensus(
        {"home": {"byBookmaker": {"a": {"odds": -200}, "b": {"odds": 105}}},
         "away": {"byBookmaker": {"a": {"odds": 170}, "b": {"odds": -125}}}},
        books=("a", "b"))
    quotes_weighted = _consensus(
        {"home": {"byBookmaker": {"a": {"odds": -200}, "b": {"odds": 105}}},
         "away": {"byBookmaker": {"a": {"odds": 170}, "b": {"odds": -125}}}},
        books=("a", "b"), weights={"a": 3.0, "b": 1.0})
    # weighting "a" more heavily must pull the consensus CLOSER to a's own
    # number than the plain unweighted average was.
    unweighted_gap = abs(quotes_unweighted["home"].fair_prob - fair_a["home"])
    weighted_gap = abs(quotes_weighted["home"].fair_prob - fair_a["home"])
    assert weighted_gap < unweighted_gap


def test_consensus_book_missing_from_weights_dict_falls_back_to_weight_one():
    # A book present in `books` but absent from the weights mapping must
    # not be silently dropped or zero-weighted.
    quotes = _consensus(
        {"home": {"byBookmaker": {"a": {"odds": -110}, "unknown_book": {"odds": -110}}},
         "away": {"byBookmaker": {"a": {"odds": -110}, "unknown_book": {"odds": -110}}}},
        books=("a", "unknown_book"), weights={"a": 5.0})
    assert quotes is not None
    assert quotes["home"].n_books == 2


def test_moneyline_book_weights_favor_pinnacle_and_bookmakereu():
    # Regression-pins the real backtest finding (2026-09-19): moneyline
    # calibration genuinely differs by book (Pinnacle/Bookmaker.eu roughly
    # 2x better Brier than BetOnline/Circa) - the weights must reflect
    # that ordering, not be accidentally flat or inverted.
    assert MONEYLINE_BOOK_WEIGHTS["pinnacle"] > MONEYLINE_BOOK_WEIGHTS["betonline"]
    assert MONEYLINE_BOOK_WEIGHTS["bookmakereu"] > MONEYLINE_BOOK_WEIGHTS["circa"]


def test_moneyline_happy_path_probs_sum_to_one():
    game, reject = normalize_sharp_moneyline(_event(), "nfl", books=BOOKS)
    assert reject is None
    assert game is not None
    total = sum(q.fair_prob for q in game.sides.values())
    assert total == pytest.approx(1.0)


def test_moneyline_match_key_matches_venue_format():
    game, _ = normalize_sharp_moneyline(_event(), "nfl", books=BOOKS)
    assert game.match_key.startswith("nflgame|2026-09-13|")


def test_moneyline_unresolved_team_name_is_rejected():
    game, reject = normalize_sharp_moneyline(
        _event(away_name="Not A Real Team"), "nfl", books=BOOKS)
    assert game is None
    assert "unresolved" in reject.reason


def test_moneyline_missing_starts_at_is_rejected():
    game, reject = normalize_sharp_moneyline(
        _event(starts_at=""), "nfl", books=BOOKS)
    assert game is None
    assert "startsAt" in reject.reason


def test_moneyline_missing_odds_is_rejected():
    game, reject = normalize_sharp_moneyline(
        _event(include_ml=False), "nfl", books=BOOKS)
    assert game is None
    assert "missing moneyline oddIDs" in reject.reason


def test_moneyline_no_book_coverage_is_rejected():
    game, reject = normalize_sharp_moneyline(
        _event(books=()), "nfl", books=BOOKS)
    assert game is None
    assert "no book quoted" in reject.reason


def test_moneyline_cfb_school_name_resolves():
    game, reject = normalize_sharp_moneyline(
        _event(away_name="Ohio State Buckeyes", home_name="Michigan Wolverines"),
        "cfb", books=BOOKS)
    assert reject is None
    assert game is not None
    # cfb_teams.normalize_team() canonicalizes to the full normalized
    # string (no separate short code, unlike nfl_teams) - confirmed in
    # bot/cfb_teams.py's own docstring.
    assert set(game.sides.keys()) == {"ohio state buckeyes", "michigan wolverines"}


# --- total -------------------------------------------------------------


def test_total_happy_path_probs_sum_to_one():
    total, reject = normalize_sharp_total(_event(), "nfl", books=BOOKS)
    assert reject is None
    assert total is not None
    assert sum(q.fair_prob for q in total.sides.values()) == pytest.approx(1.0)
    assert total.line == pytest.approx(44.5)


def test_total_missing_line_is_rejected():
    ev = _event()
    del ev["odds"]["points-all-game-ou-over"]["bookOverUnder"]
    total, reject = normalize_sharp_total(ev, "nfl", books=BOOKS)
    assert total is None
    assert "line" in reject.reason


def test_total_book_quoting_different_line_is_excluded_not_blended():
    # one book quotes a totally different total (a stale/off-market quote) -
    # it should be excluded from the consensus, not silently blended in.
    ev = _event(total_line=44.5, books=("draftkings", "fanduel"))
    ev["odds"]["points-all-game-ou-over"]["byBookmaker"]["fanduel"]["overUnder"] = "51.0"
    ev["odds"]["points-all-game-ou-under"]["byBookmaker"]["fanduel"]["overUnder"] = "51.0"
    total, reject = normalize_sharp_total(ev, "nfl", books=("draftkings", "fanduel"))
    assert reject is None
    assert total.sides["over"].n_books == 1  # only draftkings qualified
    assert "fanduel" not in total.sides["over"].per_book


# --- spread --------------------------------------------------------------


def test_spread_produces_two_records_one_per_team():
    records, rejects = normalize_sharp_spreads(_event(), "nfl", books=BOOKS)
    assert rejects == []
    assert len(records) == 2
    teams = {r.team for r in records}
    assert teams == {"jets", "titans"}


def test_spread_cover_and_no_cover_sum_to_one_per_record():
    records, _ = normalize_sharp_spreads(_event(), "nfl", books=BOOKS)
    for r in records:
        assert r.sides["cover"].fair_prob + r.sides["no_cover"].fair_prob == pytest.approx(1.0)


def test_spread_uses_the_correct_per_side_reference_line():
    """
    Regression test for the real bug found running this live: home's line
    (+3.5) and away's line (-3.5) are OPPOSITE SIGNS by design. Using one
    shared reference line for both sides silently excluded every book on
    whichever side didn't match it, and with only one book in the fixture
    that meant a total ingest failure. This asserts both sides succeed
    with a real book counted on EACH side independently.
    """
    records, rejects = normalize_sharp_spreads(
        _event(home_spread_line=-3.5, away_spread_line=3.5), "nfl", books=BOOKS)
    assert rejects == []
    assert len(records) == 2
    for r in records:
        assert r.sides["cover"].n_books == len(BOOKS)
        assert r.sides["no_cover"].n_books == len(BOOKS)


def test_spread_book_quoting_a_different_line_on_one_side_is_excluded():
    # bovada-equivalent quoting +8.5 instead of the +3.5 everyone else has
    # on the home side only - should be excluded from home's consensus but
    # not break the away side or the overall ingest.
    ev = _event(home_spread_line=-3.5, away_spread_line=3.5, books=("draftkings", "fanduel"),
               spread_book_overrides={("home", "fanduel"): -4.5})
    records, rejects = normalize_sharp_spreads(ev, "nfl", books=("draftkings", "fanduel"))
    assert rejects == []
    home_rec = next(r for r in records if r.team == "titans")
    assert home_rec.sides["cover"].n_books == 1  # only draftkings agreed on -3.5


def test_spread_missing_line_is_rejected():
    ev = _event()
    del ev["odds"]["points-home-game-sp-home"]["bookSpread"]
    records, rejects = normalize_sharp_spreads(ev, "nfl", books=BOOKS)
    assert records == []
    assert len(rejects) == 1
    assert "line" in rejects[0].reason


def test_spread_missing_odds_is_rejected():
    records, rejects = normalize_sharp_spreads(
        _event(include_spread=False), "nfl", books=BOOKS)
    assert records == []
    assert "missing spread oddIDs" in rejects[0].reason


# --- team total (CFB only), added 2026-09-18 --------------------------------
# CFB team names (not NFL's "Jets"/"Titans" defaults) since team_total is
# only wired for CFB - see sharp_ingest.normalize_sharp_team_totals()'s
# docstring for why NFL/tennis aren't in scope.


def _cfb_event(**kwargs):
    kwargs.setdefault("away_name", "Purdue")
    kwargs.setdefault("home_name", "Wake Forest")
    kwargs.setdefault("include_team_total", True)
    return _event(**kwargs)


def test_team_total_produces_two_records_one_per_team():
    records, rejects = normalize_sharp_team_totals(_cfb_event(), "cfb", books=BOOKS)
    assert rejects == []
    assert len(records) == 2
    teams = {r.team for r in records}
    assert teams == {"purdue", "wake forest"}


def test_team_total_uses_the_correct_per_team_line_not_the_combined_total():
    # Regression pin for the real live finding this was built on: each
    # team's own line (confirmed live 21.5/28.5) is genuinely different
    # from the combined game total (44.5 in this fixture) - a bug here
    # would silently reuse the combined line for both teams instead.
    records, _ = normalize_sharp_team_totals(
        _cfb_event(away_team_total_line=21.5, home_team_total_line=28.5,
                   total_line=44.5), "cfb", books=BOOKS)
    lines = {r.team: r.line for r in records}
    assert lines == {"purdue": 21.5, "wake forest": 28.5}


def test_team_total_yes_and_no_sum_to_one_per_record():
    records, _ = normalize_sharp_team_totals(_cfb_event(), "cfb", books=BOOKS)
    for r in records:
        assert r.sides["yes"].fair_prob + r.sides["no"].fair_prob == pytest.approx(1.0)


def test_team_total_match_key_matches_venue_format():
    records, _ = normalize_sharp_team_totals(_cfb_event(), "cfb", books=BOOKS)
    purdue_rec = next(r for r in records if r.team == "purdue")
    assert purdue_rec.match_key == "cfbteamtotal|2026-09-13|purdue|21.5"


def test_team_total_missing_odds_for_one_team_is_a_partial_reject():
    ev = _cfb_event()
    del ev["odds"]["points-away-game-ou-over"]
    records, rejects = normalize_sharp_team_totals(ev, "cfb", books=BOOKS)
    # home team still succeeds even though away's oddIDs are missing
    assert len(records) == 1
    assert records[0].team == "wake forest"
    assert len(rejects) == 1
    assert "purdue" in rejects[0].reason


def test_team_total_empty_team_name_is_rejected():
    # cfb_teams.resolve() (unlike nfl_teams', which validates against a
    # fixed roster) never guesses OR rejects an unrecognized-but-nonempty
    # name - it just normalizes whatever text it's given, same as every
    # other CFB family here. Only a genuinely empty name returns None.
    records, rejects = normalize_sharp_team_totals(
        _cfb_event(away_name=""), "cfb", books=BOOKS)
    assert records == []
    assert "unresolved" in rejects[0].reason


# --- team total, extended to NFL 2026-09-19 (Michael: "attempt to
# expand to more market") ---------------------------------------------


def test_team_total_nfl_is_now_wired_up():
    from bot.sharp_ingest import _GAME_KEY, _MATCH_KEY
    assert "team_total" in _MATCH_KEY["nfl"]
    assert "team_total" in _GAME_KEY["nfl"]


def test_team_total_nfl_produces_two_records_one_per_team():
    records, rejects = normalize_sharp_team_totals(
        _event(include_team_total=True), "nfl", books=BOOKS)
    assert rejects == []
    assert len(records) == 2
    teams = {r.team for r in records}
    assert teams == {"jets", "titans"}  # _event()'s NFL defaults


def test_team_total_nfl_match_key_matches_venue_format():
    records, _ = normalize_sharp_team_totals(
        _event(include_team_total=True, away_team_total_line=21.5,
               home_team_total_line=28.5), "nfl", books=BOOKS)
    away_rec = next(r for r in records if r.team == "jets")
    assert away_rec.match_key == "nflteamtotal|2026-09-13|jets|21.5"


def test_away_equals_home_is_rejected():
    game, reject = normalize_sharp_moneyline(
        _event(away_name="Tennessee Titans", home_name="Tennessee Titans"),
        "nfl", books=BOOKS)
    assert game is None
    assert "away == home" in reject.reason


# --- tennis match winner -----------------------------------------------
#
# These fixtures were originally hand-built guesses (2026-09-14, before
# Pro access existed) at the real SportsGameOdds tennis event/oddID
# shape. CONFIRMED CORRECT live 2026-09-15 against real Pro-tier WTA
# data — same "points-away-game-ml-away"/"points-home-game-ml-home"
# oddIDs as NFL/CFB, same teams.away/teams.home structure — see
# normalize_sharp_tennis_match()'s docstring for the real verification
# run (12 real records, 0 unresolved-name rejects). These tests still
# just prove the PLUMBING against a synthetic fixture, same as every
# other test in this file — the shape itself is no longer a guess.

from bot.sharp_ingest import ingest_sharp_tennis_match, normalize_sharp_tennis_match  # noqa: E402


def _tennis_event(a_name="Novak Djokovic", b_name="Carlos Alcaraz",
                  starts_at="2026-09-13T17:00:00.000Z",
                  a_ml=-150, b_ml=130, books=BOOKS, include_ml=True):
    odds = {}
    if include_ml:
        odds["points-away-game-ml-away"] = {
            "byBookmaker": {b: _quote(a_ml) for b in books}}
        odds["points-home-game-ml-home"] = {
            "byBookmaker": {b: _quote(b_ml) for b in books}}
    return {
        "eventID": "tevt1",
        "status": {"startsAt": starts_at},
        "teams": {
            "away": {"names": {"long": a_name}},
            "home": {"names": {"long": b_name}},
        },
        "odds": odds,
    }


def test_tennis_match_happy_path_probs_sum_to_one():
    match, reject = normalize_sharp_tennis_match(_tennis_event(), "tennis_atp", books=BOOKS)
    assert reject is None
    assert match is not None
    assert sum(q.fair_prob for q in match.sides.values()) == pytest.approx(1.0)


def test_tennis_match_key_is_tour_scoped_and_alphabetically_sorted():
    match, _ = normalize_sharp_tennis_match(_tennis_event(), "tennis_atp", books=BOOKS)
    assert match.match_key.startswith("tennisatpmatch|2026-09-13|")
    # sorted: "Carlos Alcaraz" resolves before "Novak Djokovic" alphabetically
    lo, hi = match.match_key.split("|")[2].split("-")
    assert lo < hi


def test_tennis_match_wta_and_atp_never_collide_on_match_key():
    atp, _ = normalize_sharp_tennis_match(_tennis_event(), "tennis_atp", books=BOOKS)
    wta, _ = normalize_sharp_tennis_match(_tennis_event(), "tennis_wta", books=BOOKS)
    assert atp.match_key != wta.match_key
    assert atp.sport == "tennis_atp"
    assert wta.sport == "tennis_wta"


def test_tennis_match_unresolved_player_name_is_rejected():
    match, reject = normalize_sharp_tennis_match(
        _tennis_event(a_name=""), "tennis_atp", books=BOOKS)
    assert match is None
    assert "unresolved" in reject.reason


def test_tennis_match_missing_odds_is_rejected():
    match, reject = normalize_sharp_tennis_match(
        _tennis_event(include_ml=False), "tennis_atp", books=BOOKS)
    assert match is None
    assert "missing moneyline oddIDs" in reject.reason


def test_tennis_match_players_equal_is_rejected():
    match, reject = normalize_sharp_tennis_match(
        _tennis_event(a_name="Novak Djokovic", b_name="Novak Djokovic"),
        "tennis_atp", books=BOOKS)
    assert match is None
    assert "player_a == player_b" in reject.reason


def test_ingest_sharp_tennis_match_smoke(monkeypatch):
    from bot import sharp_ingest

    monkeypatch.setattr(
        sharp_ingest.sgo, "iter_events",
        lambda sport, **kwargs: iter([_tennis_event()]))
    result = ingest_sharp_tennis_match("tennis_wta", books=BOOKS)
    assert len(result.records) == 1
    assert result.rejects == []


def test_consensus_records_each_books_older_update_time():
    from bot.sharp_ingest import _consensus
    odds = {
        "a": {"byBookmaker": {"pinnacle": {"odds": "-110", "lastUpdatedAt": "2026-11-29T18:00:10.000Z"},
                              "circa": {"odds": "-105"}}},
        "b": {"byBookmaker": {"pinnacle": {"odds": "-110", "lastUpdatedAt": "2026-11-29T18:00:00.000Z"},
                              "circa": {"odds": "-115"}}},
    }
    q = _consensus(odds, ("pinnacle", "circa"))
    from datetime import datetime, timezone
    assert q["a"].book_updated == {"pinnacle": datetime(2026, 11, 29, 18, 0, 0, tzinfo=timezone.utc).timestamp()}
    assert q["a"].n_books == 2   # a book with no timestamp still counts toward the consensus


def test_every_normalizer_keeps_each_books_update_time():
    """Regression (2026-11-30): moneyline/spread/tennis rebuilt their SharpQuotes without
    book_updated, so every lone in-play sharp book read 'age unknown' and was refused."""
    from bot import owls_feed as of, sharp_ingest as si
    def ev(home, away, league, eid):
        b = {"key": "pinnacle", "last_update": "2026-11-30T10:00:00Z", "markets": [
            {"key": "h2h", "last_update": "2026-11-30T10:00:00Z", "outcomes": [{"name": home, "price": -150}, {"name": away, "price": 130}]},
            {"key": "spreads", "last_update": "2026-11-30T10:00:00Z", "outcomes": [
                {"name": home, "price": -110, "point": -3.5}, {"name": away, "price": -110, "point": 3.5}]}]}
        return of.build_events(league, {"pinnacle": [{"home_team": home, "away_team": away, "eventId": eid,
            "commence_time": "2026-11-30T18:00:00Z", "status": "scheduled", "league": "ATP", "bookmakers": [b]}]}, now=0)[0]
    nfl = ev("Kansas City Chiefs", "Los Angeles Rams", "NFL", "nfl:R@K-20261130")
    ten = ev("Lorenzo Rottoli", "Vladislav Melnic", "ATP", "tennis:V@L-20261130")
    ten["odds"] = {k: v for k, v in ten["odds"].items() if "-ml-" in k}
    sp, rej = si.normalize_sharp_spreads(nfl, "nfl")
    assert sp, rej
    for rec in (si.normalize_sharp_moneyline(nfl, "nfl")[0], sp[0],
                si.normalize_sharp_tennis_match(ten, "tennis_atp")[0]):
        assert all(q.book_updated.get("pinnacle") for q in rec.sides.values()), rec
