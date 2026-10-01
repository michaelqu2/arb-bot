"""
Smoke tests for bot/ev_registry.py's dispatch tables — the shared
(sport, family) -> function maps bot/ev_main.py, bot/ev_live.py, and
bot/ev_executor.py all import from. No live network calls; just proves
every (sport, family) key present in VENUE_INGEST has a matching
SHARP_INGEST[family] and LOG_EVAL[key] entry, which is exactly the kind
of wiring gap "imports cleanly" and "tests pass" won't catch on their own
(see CLAUDE.md's writeup of the real ev_executor wiring gap this project
already found once the same way).
"""

from bot.ev_registry import LOG_EVAL, SHARP_INGEST, VENUE_INGEST


def test_every_venue_ingest_key_has_a_log_eval_entry():
    for key in VENUE_INGEST:
        assert key in LOG_EVAL, f"{key} has no LOG_EVAL entry"


def test_every_venue_ingest_key_has_a_sharp_ingest_entry_for_its_family():
    for sport, family in VENUE_INGEST:
        assert family in SHARP_INGEST, f"family {family!r} (from {sport}) has no SHARP_INGEST entry"


def test_tennis_atp_and_wta_are_both_registered():
    assert ("tennis_atp", "match") in VENUE_INGEST
    assert ("tennis_wta", "match") in VENUE_INGEST
    assert ("tennis_atp", "match") in LOG_EVAL
    assert ("tennis_wta", "match") in LOG_EVAL
    assert "match" in SHARP_INGEST


def test_mlb_is_registered_for_game_total_spread_team_total():
    for family in ("game", "total", "spread", "team_total"):
        assert ("mlb", family) in VENUE_INGEST
        assert ("mlb", family) in LOG_EVAL


def test_all_venue_ingest_entries_are_callable():
    for key, fn in VENUE_INGEST.items():
        assert callable(fn), key


def test_all_log_eval_entries_are_callable():
    for key, fn in LOG_EVAL.items():
        assert callable(fn), key
