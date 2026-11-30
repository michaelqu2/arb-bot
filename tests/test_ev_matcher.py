"""
Adversarial tests for bot/ev_matcher.py. Plain pytest functions with
`_`-prefixed factory helpers, matching this repo's existing style
(e.g. test_arb_scanner_nfl.py).
"""

from datetime import date

import pytest

from bot import config, ev_matcher
from bot.ev_matcher import match_against_sharp
from bot.nfl_ingest import GameSide, NormalizedGame
from bot.sharp_ingest import NormalizedSharpGame, SharpQuote


@pytest.fixture(autouse=True)
def _isolated_db_and_dynamic_param_cache(tmp_path, monkeypatch):
    # sharp_flags() reads bot/ev_recalibrate.py's live-tuned thresholds
    # via db.get_dynamic_param() (added 2026-09-21) - point every test at
    # an isolated, empty DB (get_dynamic_param() fails closed to the
    # passed default when the table/file doesn't exist) so these tests
    # never read from, and are never made flaky by, the real production
    # DB's actual recalibrated values. The tiny in-process cache
    # (ev_matcher._dynamic_param_cache) must also not leak a value cached
    # by an earlier test into this one.
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(ev_matcher, "_dynamic_param_cache", {})


def _venue_game(ask_away=0.45, ask_home=0.55, two_sided=True):
    sides = {
        "bears": GameSide(team="bears", ref="kalshi-bears", bid=None,
                          ask=ask_away, price_source="test"),
    }
    if two_sided:
        sides["panthers"] = GameSide(team="panthers", ref="kalshi-panthers",
                                     bid=None, ask=ask_home, price_source="test")
    return NormalizedGame(
        venue="kalshi", sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", event_ref="kalshi-g", sides=sides,
        match_key="nflgame|2026-09-13|bears-panthers",
        game_key="nfl|2026-09-13|bears@panthers",
    )


def _sharp_game(fair_away=0.40, fair_home=0.60, n_books=3):
    sides = {
        "bears": SharpQuote(outcome="bears", fair_prob=fair_away, n_books=n_books),
        "panthers": SharpQuote(outcome="panthers", fair_prob=fair_home, n_books=n_books),
    }
    return NormalizedSharpGame(
        sport="nfl", game_date=date(2026, 9, 13), away="bears", home="panthers",
        event_ref="sgo-evt1", sides=sides,
        match_key="nflgame|2026-09-13|bears-panthers",
        game_key="nfl|2026-09-13|bears@panthers",
    )


def test_matches_on_shared_match_key():
    matched, rejects = match_against_sharp(
        [_venue_game()], [_sharp_game()], "kalshi", "nfl", "game")
    assert len(matched) == 1
    assert rejects == []
    m = matched[0]
    assert m.venue == "kalshi"
    assert m.sport == "nfl"
    assert m.family == "game"
    assert m.away == "bears"
    assert m.home == "panthers"


def test_no_sharp_coverage_is_silently_skipped_not_rejected():
    matched, rejects = match_against_sharp([_venue_game()], [], "kalshi", "nfl", "game")
    assert matched == []
    assert rejects == []  # missing coverage isn't an error


def test_ambiguous_duplicate_match_key_is_rejected():
    v1 = _venue_game()
    v2 = _venue_game()
    matched, rejects = match_against_sharp([v1, v2], [_sharp_game()], "kalshi", "nfl", "game")
    assert matched == []
    assert len(rejects) == 1
    assert "ambiguous" in rejects[0].reason


def test_team_set_mismatch_is_rejected():
    sharp = _sharp_game()
    sharp.away = "eagles"  # same match_key namespace but different real teams
    matched, rejects = match_against_sharp([_venue_game()], [sharp], "kalshi", "nfl", "game")
    assert matched == []
    assert len(rejects) == 1
    assert "team-set mismatch" in rejects[0].reason


def test_venue_not_two_sided_is_flagged():
    matched, _ = match_against_sharp(
        [_venue_game(two_sided=False)], [_sharp_game()], "kalshi", "nfl", "game")
    assert len(matched) == 1
    assert any("not two-sided" in f for f in matched[0].flags)
    assert matched[0].tradeable() is False


def test_low_book_confidence_is_flagged():
    matched, _ = match_against_sharp(
        [_venue_game()], [_sharp_game(n_books=1)], "kalshi", "nfl", "game")
    assert len(matched) == 1
    assert any("low confidence" in f for f in matched[0].flags)


# --- Redesigned 2026-09-21 (Michael: "for single book edge, if it is big
# then you should bet it. for multiple, see if these sharp book disagree
# with one another to see if it misses stuff.") - single-book bypass on a
# big edge, and multi-book disagreement replacing plain book-count. ------


def test_single_book_with_a_big_edge_is_not_flagged(monkeypatch):
    monkeypatch.setattr(config, "EV_SINGLE_BOOK_MIN_EDGE", 0.15)
    # venue ask 0.45 vs sharp fair_prob 0.65 -> 20-point apparent edge,
    # above the 15% bar - a single book, but trusted anyway.
    matched, _ = match_against_sharp(
        [_venue_game(ask_away=0.45)],
        [_sharp_game(fair_away=0.65, fair_home=0.35, n_books=1)],
        "kalshi", "nfl", "game")
    assert len(matched) == 1
    assert matched[0].flags == []
    assert matched[0].tradeable() is True


def test_single_book_with_a_small_edge_is_still_flagged(monkeypatch):
    monkeypatch.setattr(config, "EV_SINGLE_BOOK_MIN_EDGE", 0.15)
    # venue ask 0.45 vs sharp fair_prob 0.48 -> only a 3-point apparent
    # edge, below the 15% bar - exactly where one book's own error could
    # explain the whole thing.
    matched, _ = match_against_sharp(
        [_venue_game(ask_away=0.45)],
        [_sharp_game(fair_away=0.48, fair_home=0.52, n_books=1)],
        "kalshi", "nfl", "game")
    assert len(matched) == 1
    assert any("low confidence" in f for f in matched[0].flags)


def test_single_book_with_no_venue_ask_is_flagged_regardless_of_edge(monkeypatch):
    monkeypatch.setattr(config, "EV_SINGLE_BOOK_MIN_EDGE", 0.15)
    matched, _ = match_against_sharp(
        [_venue_game(two_sided=False)],
        [_sharp_game(n_books=1)], "kalshi", "nfl", "game")
    assert len(matched) == 1
    assert any("no venue ask" in f for f in matched[0].flags)


def test_multi_book_disagreement_is_flagged(monkeypatch):
    monkeypatch.setattr(config, "EV_MAX_BOOK_DISAGREEMENT", 0.08)
    sharp = _sharp_game(fair_away=0.44, fair_home=0.56, n_books=3)
    # per_book spread of 0.20 (0.30 to 0.50) on 'bears' - way past the 8%
    # disagreement threshold even though 3 books quoted it.
    sharp.sides["bears"].per_book = {"pinnacle": 0.30, "circa": 0.50, "betonline": 0.52}
    matched, _ = match_against_sharp(
        [_venue_game()], [sharp], "kalshi", "nfl", "game")
    assert len(matched) == 1
    assert any("disagree" in f for f in matched[0].flags)


def test_multi_book_agreement_is_not_flagged(monkeypatch):
    monkeypatch.setattr(config, "EV_MAX_BOOK_DISAGREEMENT", 0.08)
    sharp = _sharp_game(fair_away=0.40, fair_home=0.60, n_books=3)
    # per_book spread of only 0.02 - well within the 8% bar.
    sharp.sides["bears"].per_book = {"pinnacle": 0.39, "circa": 0.40, "betonline": 0.41}
    sharp.sides["panthers"].per_book = {"pinnacle": 0.59, "circa": 0.60, "betonline": 0.61}
    matched, _ = match_against_sharp(
        [_venue_game()], [sharp], "kalshi", "nfl", "game")
    assert len(matched) == 1
    assert matched[0].flags == []
    assert matched[0].tradeable() is True


def test_multi_book_with_no_per_book_data_is_not_flagged_for_disagreement(monkeypatch):
    """A record built without per_book detail (e.g. an older/simplified
    fixture) can't have its disagreement checked - must not crash or
    false-flag on empty data."""
    monkeypatch.setattr(config, "EV_MAX_BOOK_DISAGREEMENT", 0.08)
    matched, _ = match_against_sharp(
        [_venue_game()], [_sharp_game(n_books=3)], "kalshi", "nfl", "game")
    assert len(matched) == 1
    assert matched[0].flags == []


def test_clean_match_has_no_flags_and_is_tradeable():
    matched, _ = match_against_sharp([_venue_game()], [_sharp_game()], "kalshi", "nfl", "game")
    assert matched[0].flags == []
    assert matched[0].tradeable() is True


def test_venue_label_and_family_are_threaded_through():
    matched, _ = match_against_sharp(
        [_venue_game()], [_sharp_game()], "polymarket_us", "nfl", "game")
    assert matched[0].venue == "polymarket_us"


# --- tennis (player_a/player_b/match_date, not away/home/game_date) ----
#
# Tennis venue records (bot/tennis_ingest.py's NormalizedMatch) have no
# home team at all - they carry player_a/player_b/match_date instead.
# match_against_sharp() is documented as generic sport-agnostic join
# plumbing; these tests prove it actually IS, by joining a tennis-shaped
# venue record against a NormalizedSharpGame sharp record (which DOES
# have away/home, reused as-is for tennis by sharp_ingest.py) and
# confirming the join, team-set check, and MatchedVsSharp.away/.home
# population all still work correctly across the naming mismatch.

from datetime import date as _date

from bot.tennis_ingest import NormalizedMatch, Side as _TennisSide


def _tennis_venue_match(ask_a=0.40, ask_b=0.60):
    sides = {
        "djokovic": _TennisSide(side="djokovic", ref="kalshi-djokovic", bid=None,
                                ask=ask_a, price_source="kalshi_top_of_book"),
        "alcaraz": _TennisSide(side="alcaraz", ref="kalshi-alcaraz", bid=None,
                               ask=ask_b, price_source="kalshi_top_of_book"),
    }
    return NormalizedMatch(
        venue="kalshi", sport="tennis", tour="atp", match_date=_date(2026, 9, 13),
        player_a="alcaraz", player_b="djokovic", event_ref="kalshi-evt",
        sides=sides, match_key="tennisatpmatch|2026-09-13|alcaraz-djokovic",
        game_key="tennisatpmatch|2026-09-13|djokovic-alcaraz",
    )


def _tennis_sharp_match(fair_a=0.35, fair_b=0.65, n_books=3):
    sides = {
        "djokovic": SharpQuote(outcome="djokovic", fair_prob=fair_b, n_books=n_books),
        "alcaraz": SharpQuote(outcome="alcaraz", fair_prob=fair_a, n_books=n_books),
    }
    return NormalizedSharpGame(
        sport="tennis_atp", game_date=_date(2026, 9, 13), away="alcaraz",
        home="djokovic", event_ref="sgo-tevt", sides=sides,
        match_key="tennisatpmatch|2026-09-13|alcaraz-djokovic",
        game_key="tennisatpmatch|2026-09-13|djokovic-alcaraz",
    )


def test_tennis_venue_record_joins_via_player_a_player_b_fallback():
    matched, rejects = match_against_sharp(
        [_tennis_venue_match()], [_tennis_sharp_match()], "kalshi", "tennis_atp", "match")
    assert rejects == []
    assert len(matched) == 1
    m = matched[0]
    assert {m.away, m.home} == {"alcaraz", "djokovic"}
    assert m.game_date == _date(2026, 9, 13)
    assert m.family == "match"


def test_tennis_team_set_mismatch_still_detected_via_fallback():
    sharp = _tennis_sharp_match()
    sharp.away = "nadal"  # doesn't match venue's player_a/player_b at all
    matched, rejects = match_against_sharp(
        [_tennis_venue_match()], [sharp], "kalshi", "tennis_atp", "match")
    assert matched == []
    assert len(rejects) == 1
    assert "team-set mismatch" in rejects[0].reason


# --- Paper-only, simulation-matching single-book rule (2026-11-29) ---

def _one_book_sharp(fair_away, ts, live):
    g = _sharp_game(fair_away=fair_away, fair_home=1 - fair_away, n_books=1)
    for q in g.sides.values():
        q.book_updated = {"pinnacle": ts}
    g.raw = {"event": {"status": {"live": live}}}
    return g


def test_paper_trusts_one_sharp_book_at_the_normal_bar(monkeypatch):
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(config, "EV_PAPER_SINGLE_BOOK_MIN_EDGE", 0.02)
    import time
    matched, _ = match_against_sharp([_venue_game(ask_away=0.45)],
                                     [_one_book_sharp(0.48, time.time(), live=False)], "kalshi", "nfl", "game")
    assert matched[0].flags == []


def test_real_orders_keep_the_15pct_single_book_bar(monkeypatch):
    monkeypatch.setattr(config, "EV_DRY_RUN", False)
    monkeypatch.setattr(config, "EV_PAPER_SINGLE_BOOK_MIN_EDGE", 0.02)
    import time
    matched, _ = match_against_sharp([_venue_game(ask_away=0.45)],
                                     [_one_book_sharp(0.48, time.time(), live=False)], "kalshi", "nfl", "game")
    assert any("only 1" in f for f in matched[0].flags)


def test_paper_in_play_one_book_must_be_fresh(monkeypatch):
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(config, "EV_PAPER_SINGLE_BOOK_MIN_EDGE", 0.02)
    monkeypatch.setattr(config, "EV_PAPER_LIVE_MAX_SHARP_AGE_S", 120)
    import time
    fresh, _ = match_against_sharp([_venue_game(ask_away=0.45)],
                                   [_one_book_sharp(0.48, time.time() - 30, live=True)], "kalshi", "nfl", "game")
    stale, _ = match_against_sharp([_venue_game(ask_away=0.45)],
                                   [_one_book_sharp(0.48, time.time() - 600, live=True)], "kalshi", "nfl", "game")
    unknown = _sharp_game(fair_away=0.48, fair_home=0.52, n_books=1)
    unknown.raw = {"event": {"status": {"live": True}}}
    unk, _ = match_against_sharp([_venue_game(ask_away=0.45)], [unknown], "kalshi", "nfl", "game")
    assert fresh[0].flags == []
    assert any("old" in f for f in stale[0].flags)
    assert any("unknown old" in f for f in unk[0].flags)
