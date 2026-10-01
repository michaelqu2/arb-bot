"""
Adversarial tests for bot/ev_liveness.py — the pre-game/in-game handoff
signal. Plain pytest functions with `_`-prefixed factory helpers.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from bot.ev_liveness import elapsed_fraction, is_live
from bot.ev_matcher import MatchedVsSharp
from bot.nfl_ingest import GameSide, NormalizedGame
from bot.sharp_ingest import NormalizedSharpGame, SharpQuote

NOW = datetime(2026, 9, 13, 20, 0, 0, tzinfo=timezone.utc)


def _sharp(starts_at=None):
    sides = {"bears": SharpQuote("bears", 0.5, 3), "panthers": SharpQuote("panthers", 0.5, 3)}
    raw = {"event": {"status": {"startsAt": starts_at}}} if starts_at else None
    return NormalizedSharpGame(sport="nfl", game_date=date(2026, 9, 13), away="bears",
                               home="panthers", event_ref="s", sides=sides,
                               match_key="k", game_key="k", raw=raw)


def _matched(venue, live_state=None, start_utc=None, sport="nfl", sharp=None):
    sides = {"bears": GameSide("bears", "v-bears", None, 0.4, "t"),
            "panthers": GameSide("panthers", "v-panthers", None, 0.6, "t")}
    record = NormalizedGame(venue=venue, sport=sport, game_date=date(2026, 9, 13),
                            away="bears", home="panthers", event_ref=venue, sides=sides,
                            match_key="k", game_key="k", start_utc=start_utc)
    if live_state is not None:
        record.live_state = live_state
    return MatchedVsSharp(match_key="k", game_date=date(2026, 9, 13), away="bears",
                          home="panthers", venue=venue, sport=sport, family="game",
                          venue_record=record, sharp_record=sharp or _sharp(), flags=[])


# --- Polymarket signal takes priority ---------------------------------


def test_polymarket_pregame_state_is_not_live():
    m = _matched("polymarket_us", live_state="")
    assert is_live(m, now=NOW) is False


def test_polymarket_ns_state_is_not_live():
    m = _matched("polymarket_us", live_state="NS")
    assert is_live(m, now=NOW) is False


def test_polymarket_period_state_is_live():
    m = _matched("polymarket_us", live_state="Top 3rd")
    assert is_live(m, now=NOW) is True


def test_polymarket_signal_overrides_time_window_even_if_kickoff_far_in_past():
    # a live_state signal is trusted even if the time-window heuristic
    # alone would have said "long over" - the real venue signal wins.
    m = _matched("polymarket_us", live_state="4th Quarter",
                start_utc=NOW - timedelta(hours=10))
    assert is_live(m, now=NOW) is True


def test_polymarket_signal_overrides_time_window_even_if_kickoff_is_future():
    m = _matched("polymarket_us", live_state="", start_utc=NOW + timedelta(hours=1))
    assert is_live(m, now=NOW) is False


# --- Kalshi always falls back to the time window ------------------------


def test_kalshi_record_with_no_live_state_falls_back_to_time_window_live():
    m = _matched("kalshi", start_utc=NOW - timedelta(hours=1))
    assert is_live(m, now=NOW) is True


def test_kalshi_record_with_no_live_state_falls_back_to_time_window_not_started():
    m = _matched("kalshi", start_utc=NOW + timedelta(hours=1))
    assert is_live(m, now=NOW) is False


def test_kalshi_record_with_no_live_state_and_no_start_time_is_not_live():
    m = _matched("kalshi", start_utc=None)
    assert is_live(m, now=NOW) is False


# --- time window boundaries and per-sport duration ------------------------


def test_time_window_true_right_at_kickoff():
    m = _matched("kalshi", start_utc=NOW)
    assert is_live(m, now=NOW) is True


def test_time_window_false_after_typical_nfl_duration_elapses():
    m = _matched("kalshi", start_utc=NOW - timedelta(hours=5), sport="nfl")
    assert is_live(m, now=NOW) is False


def test_time_window_uses_longer_cfb_duration():
    # 4h15m after kickoff: past NFL's 4h window but still inside CFB's 4h30m
    m = _matched("kalshi", start_utc=NOW - timedelta(hours=4, minutes=15), sport="cfb")
    assert is_live(m, now=NOW) is True


# --- elapsed_fraction() -----------------------------------------------


def test_elapsed_fraction_none_without_a_real_kickoff_time():
    sharp = _sharp()  # no raw/startsAt at all
    assert elapsed_fraction(sharp, "nfl", now=NOW) is None


def test_elapsed_fraction_at_kickoff_is_zero():
    sharp = _sharp(starts_at="2026-09-13T20:00:00.000Z")
    assert elapsed_fraction(sharp, "nfl", now=NOW) == pytest.approx(0.0, abs=1e-6)


def test_elapsed_fraction_halfway_through_a_typical_nfl_game():
    kickoff = NOW - timedelta(hours=2)  # NFL's typical duration is 4h
    sharp = _sharp(starts_at=kickoff.isoformat().replace("+00:00", "Z"))
    assert elapsed_fraction(sharp, "nfl", now=NOW) == pytest.approx(0.5, abs=1e-6)


def test_elapsed_fraction_before_kickoff_is_negative():
    kickoff = NOW + timedelta(minutes=30)
    sharp = _sharp(starts_at=kickoff.isoformat().replace("+00:00", "Z"))
    assert elapsed_fraction(sharp, "nfl", now=NOW) < 0


def test_elapsed_fraction_can_exceed_one_for_a_game_that_ran_long():
    # 5h after kickoff, NFL's typical duration is 4h - not clamped, a
    # value > 1 is itself the signal (overtime/rain delay), not an error.
    kickoff = NOW - timedelta(hours=5)
    sharp = _sharp(starts_at=kickoff.isoformat().replace("+00:00", "Z"))
    assert elapsed_fraction(sharp, "nfl", now=NOW) == pytest.approx(1.25, abs=1e-6)


def test_elapsed_fraction_uses_the_right_sport_duration():
    kickoff = NOW - timedelta(hours=4)
    sharp = _sharp(starts_at=kickoff.isoformat().replace("+00:00", "Z"))
    # 4h into a game: 100% of NFL's 4h typical duration, but only ~89% of
    # CFB's 4h30m - proves the per-sport table is actually consulted.
    assert elapsed_fraction(sharp, "nfl", now=NOW) == pytest.approx(1.0, abs=1e-6)
    assert elapsed_fraction(sharp, "cfb", now=NOW) == pytest.approx(4 / 4.5, abs=1e-6)
