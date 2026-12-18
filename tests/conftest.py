"""
Suite-wide safety net (added 2026-10-11): EVERY test runs against a
throwaway SQLite file, never the live data/arb_bot.db.

Found the hard way: the real-money bots write that file, and during
2026-10-10 a few test runs (before a missing stub was added) let the
executor's clean-miss release step rewrite a real arb_fills row in it.
Per-file stubs/fixtures stay as they are; this just guarantees that if
one is ever forgotten again, the write lands in tmp_path instead.
Tests that want their own DB path (e.g. test_db_arb_fills.py) still
override config.DB_PATH themselves - their fixture runs after this one.
"""

import os

# The old arb-bot tests were written with hand-computed numbers at Polymarket's former 0.06 fee (it is 0.11 since
# late 2026; bot/config.py). They test the arithmetic, not the rate, so they keep 0.06.
os.environ.setdefault("POLYMARKET_FEE_COEF", "0.06")

import pytest

from bot import config


@pytest.fixture(autouse=True)
def _never_touch_the_live_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "test_arb_bot.db"))


@pytest.fixture(autouse=True)
def _code_defaults_not_live_env(monkeypatch, tmp_path):
    """bot/config.py reads the live .env, so a live trading switch (e.g.
    ARB_MAX_CONTRACTS=1, set 2026-10-12) used to leak into tests and change
    their results. Pin every live-tunable trading switch to its CODE default
    here; tests that need another value set it themselves."""
    for name, value in {
        "ARB_MAX_CONTRACTS": 0,
        "ARB_PARALLEL_LEGS": False,
        "ARB_LEG_MODE": "parallel",
        "PM_SYNC_EXECUTION": False,
        "ARB_LEG_RETRIES": 0,
        "KEEP_ALIVE_CONNECTIONS": False,
        "ARB_KALSHI_SLIPPAGE_CENTS": None,
        "ARB_POLY_SLIPPAGE_CENTS": None,
        "ALLOW_DISAGREEMENT_TRADES": False,
        "ALLOW_KALSHI_STALE_TRADES": False,
        "LEADLAG_LIVE": False,
        "MAKER_MODE": True,
        # server .env pauses cross-venue (CROSS_VENUE_LIVE=0); 4 live_detector
        # execution tests failed there until this was pinned (2026-11-24)
        "CROSS_VENUE_LIVE": True,
        # paper-only lower +EV bar (2026-11-28); tests expect the real 5% bar
        "MIN_EV_EDGE": config.REAL_MIN_EV_EDGE,
        # paper-only simulation-matching rules (2026-11-29); tests expect the real ones
        "EV_PAPER_SINGLE_BOOK_MIN_EDGE": config.EV_SINGLE_BOOK_MIN_EDGE,
        "EV_PAPER_MAX_BETS_PER_GAME": config.EV_MAX_BETS_PER_GAME,
    }.items():
        monkeypatch.setattr(config, name, value)
    # the live .env may say SCREENER_SOURCE=owls (2026-11-29); tests expect the default feed
    monkeypatch.setenv("SCREENER_SOURCE", "sgo")
    from bot import sgo_sharp
    monkeypatch.setattr(sgo_sharp, "ON", False)      # no background feed in tests
    from bot import owls_props
    monkeypatch.setattr(owls_props, "ON", False)     # nor here
    from bot import owls_client
    monkeypatch.setattr(owls_client, "CACHE_DIR", str(tmp_path / "owls_cache"))
    from bot import kalshi_live_books                # never open a real Kalshi stream in tests
    monkeypatch.setattr(kalshi_live_books, "ON", False)
    monkeypatch.setattr(kalshi_live_books, "LIVE", kalshi_live_books.LiveBooks())
    from bot import pm_live_books                    # nor a real Polymarket stream
    monkeypatch.setattr(pm_live_books, "ON", False)
    monkeypatch.setattr(pm_live_books, "LIVE", pm_live_books.LiveBooks())
    from bot import bet_test, screener_sim           # the simulation's own DB; the old recorders are off by default
    monkeypatch.setattr(bet_test, "DB", str(tmp_path / "bet_test.db"))
    monkeypatch.setattr(screener_sim, "OLD_RECORDERS", True)


@pytest.fixture(autouse=True)
def _no_live_alert_channels(monkeypatch):
    """The live .env has Discord webhooks / alert numbers (2026-12-18); tests never use them - a test that needs one
    sets its own."""
    from bot import pick_alert
    for name, value in {"WEBHOOK": "", "WEBHOOK_LONG": "", "WEBHOOK_SINGLES": "", "VIEW_TO": [], "REPLY_TO": [], "IMESSAGE_TO": []}.items():
        monkeypatch.setattr(pick_alert, name, value)
